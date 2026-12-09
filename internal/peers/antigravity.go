package peers

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

// Antigravity CLI (agy) summarizes each conversation in a SQLite database,
// logs its steps to a transcript file, and marks a conversation open in a
// running agy process with a flock that process holds on
// presence/<conversation id>.lock.
const antigravityPrefix = "agy:"

var antigravityID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// agy auto-denies MCP tools in print mode unless a rule allows them. These let
// a conversation woken by a message answer through the sessions tools, named
// "sessions" from `agy mcp add` or "sessions_sessions" from a sessions plugin.
const antigravityReplySettings = `{"permissions":{"allow":["mcp(sessions/*)","mcp(sessions_sessions/*)"]}}`

// IsAntigravity reports whether address names an Antigravity conversation.
func IsAntigravity(address string) bool {
	return strings.HasPrefix(address, antigravityPrefix)
}

// AntigravitySessions lists the Antigravity CLI's top-level conversations,
// newest first.
func AntigravitySessions() []Session {
	return antigravitySessions(antigravityDirectory())
}

// AntigravityTitle is the title of the Antigravity conversation at address.
func AntigravityTitle(address string) string {
	if row, ok := antigravityConversation(antigravityDirectory(), address); ok {
		return row.Title
	}
	return ""
}

// AntigravityTranscript returns the last limit messages of the Antigravity
// conversation at address, from its transcript.
func AntigravityTranscript(address string, limit int) ([]Message, error) {
	return antigravityTranscript(antigravityDirectory(), address, limit)
}

// DeliverToAntigravity starts a turn with content in the Antigravity
// conversation at address when no agy process has it open. When one does, it
// queues content under queue for that process's sessions hook to inject
// before its next model call, and reports queued.
func DeliverToAntigravity(queue, address, content string) (queued bool, err error) {
	binary, err := antigravityBinary()
	if err != nil {
		return false, err
	}
	return deliverToAntigravity(antigravityDirectory(), binary, queue, address, content, 20*time.Second)
}

// TakeAntigravityMessages removes and returns the messages queued for a
// conversation, oldest first.
func TakeAntigravityMessages(queue, conversationID string) []string {
	if !antigravityID.MatchString(conversationID) {
		return nil
	}
	directory := filepath.Join(queue, conversationID)
	entries, _ := os.ReadDir(directory)
	var messages []string
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), ".msg") {
			continue
		}
		path := filepath.Join(directory, entry.Name())
		claimed := path + ".taken"
		if os.Rename(path, claimed) != nil {
			continue
		}
		data, err := os.ReadFile(claimed)
		_ = os.Remove(claimed)
		if err == nil {
			messages = append(messages, string(data))
		}
	}
	return messages
}

func antigravityDirectory() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".gemini", "antigravity-cli")
}

func antigravityBinary() (string, error) {
	matches, _ := filepath.Glob("/opt/homebrew/Caskroom/antigravity-cli/*/antigravity")
	if len(matches) > 0 {
		return matches[len(matches)-1], nil
	}
	if path, err := exec.LookPath("agy"); err == nil {
		return path, nil
	}
	return "", errors.New("the Antigravity CLI (agy) is not installed")
}

type antigravityRow struct {
	ID         string `json:"conversation_id"`
	Title      string `json:"title"`
	Modified   string `json:"last_modified_time"`
	Workspaces string `json:"workspace_uris"`
	Status     string `json:"status"`
}

// antigravityRows reads the top-level conversations, leaving out subagents
// and killed ones. A database whose writer has gone and taken its -shm file
// cannot be opened read-only, so that case is read as immutable.
func antigravityRows(directory string) ([]antigravityRow, error) {
	path := filepath.Join(directory, "conversation_summaries.db")
	if _, err := os.Stat(path); err != nil {
		return nil, err
	}
	const query = "SELECT conversation_id, title, last_modified_time, workspace_uris, status FROM conversation_summaries " +
		"WHERE coalesce(nesting_depth, 0) = 0 AND coalesce(killed, 0) = 0 ORDER BY last_modified_time DESC"
	database := url.URL{Scheme: "file", Path: path}
	var output []byte
	var err error
	for _, mode := range []string{"mode=ro", "mode=ro&immutable=1"} {
		database.RawQuery = mode
		if output, err = exec.Command("/usr/bin/sqlite3", "-json", database.String(), query).Output(); err == nil {
			break
		}
	}
	if err != nil {
		return nil, fmt.Errorf("read Antigravity conversations: %w", err)
	}
	var rows []antigravityRow
	if len(bytes.TrimSpace(output)) == 0 {
		return nil, nil
	}
	if err := json.Unmarshal(output, &rows); err != nil {
		return nil, fmt.Errorf("decode Antigravity conversations: %w", err)
	}
	return rows, nil
}

func antigravityConversation(directory, address string) (antigravityRow, bool) {
	id, _ := strings.CutPrefix(address, antigravityPrefix)
	rows, _ := antigravityRows(directory)
	for _, row := range rows {
		if row.ID == id {
			return row, true
		}
	}
	return antigravityRow{}, false
}

// workspace is the folder the conversation runs in: the first of its
// workspaces.
func (row antigravityRow) workspace() string {
	var uris []string
	if json.Unmarshal([]byte(row.Workspaces), &uris) != nil || len(uris) == 0 {
		return ""
	}
	parsed, err := url.Parse(uris[0])
	if err != nil || parsed.Scheme != "file" {
		return ""
	}
	return parsed.Path
}

// antigravityOpen is the set of conversations a running agy process holds the
// presence lock of. lsof exits 1 when any listed file has no holder, so its
// output is read whatever its status.
func antigravityOpen(directory string) map[string]bool {
	locks, _ := filepath.Glob(filepath.Join(directory, "presence", "*.lock"))
	if len(locks) == 0 {
		return nil
	}
	output, _ := exec.Command("/usr/sbin/lsof", append([]string{"-F", "n", "--"}, locks...)...).Output()
	open := map[string]bool{}
	for line := range strings.SplitSeq(string(output), "\n") {
		if name, ok := strings.CutPrefix(line, "n"); ok {
			open[strings.TrimSuffix(filepath.Base(name), ".lock")] = true
		}
	}
	return open
}

func antigravitySessions(directory string) []Session {
	rows, err := antigravityRows(directory)
	if err != nil {
		return nil
	}
	open := antigravityOpen(directory)
	sessions := make([]Session, 0, len(rows))
	for _, row := range rows {
		status := "idle"
		if open[row.ID] {
			status = "live"
		}
		if row.Status != "" && row.Status != "CASCADE_RUN_STATUS_IDLE" {
			status = "busy"
		}
		name := row.Title
		if name == "" {
			name = "Antigravity " + row.ID[:min(8, len(row.ID))]
		}
		var updated int64
		if modified, err := time.Parse("2006-01-02 15:04:05.999999999-07:00", row.Modified); err == nil {
			updated = modified.UnixMilli()
		}
		sessions = append(sessions, Session{Address: antigravityPrefix + row.ID, Name: name, Kind: "antigravity", Status: status, CWD: row.workspace(), UpdatedAt: updated, SessionID: row.ID})
	}
	return sessions
}

var userRequest = regexp.MustCompile(`(?s)<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>`)

func antigravityTranscript(directory, address string, limit int) ([]Message, error) {
	id, ok := strings.CutPrefix(address, antigravityPrefix)
	if !ok || !antigravityID.MatchString(id) {
		return nil, fmt.Errorf("%q is not an Antigravity address", address)
	}
	tail, err := readTail(filepath.Join(directory, "brain", id, ".system_generated", "logs", "transcript.jsonl"), 8<<20)
	if errors.Is(err, os.ErrNotExist) {
		return nil, fmt.Errorf("Antigravity conversation %s has no transcript", id)
	}
	if err != nil {
		return nil, err
	}
	var messages []Message
	for _, line := range bytes.Split(tail, []byte("\n")) {
		var step struct {
			Source  string `json:"source"`
			Type    string `json:"type"`
			Content any    `json:"content"`
		}
		if json.Unmarshal(line, &step) != nil {
			continue
		}
		text, _ := step.Content.(string)
		switch {
		case step.Type == "USER_INPUT":
			if match := userRequest.FindStringSubmatch(text); match != nil {
				text = match[1]
			}
			if text = strings.TrimSpace(text); text != "" {
				messages = append(messages, Message{Role: "user", Text: text})
			}
		case step.Type == "PLANNER_RESPONSE" && step.Source == "MODEL":
			if text = strings.TrimSpace(text); text != "" {
				messages = append(messages, Message{Role: "assistant", Text: text})
			}
		}
	}
	return messages[max(len(messages)-limit, 0):], nil
}

// antigravityTrusted reports whether workspace is a folder the user trusted
// in agy. Delivery never adds trust.
func antigravityTrusted(directory, workspace string) bool {
	data, err := os.ReadFile(filepath.Join(directory, "settings.json"))
	if err != nil || workspace == "" {
		return false
	}
	var settings struct {
		TrustedWorkspaces []string `json:"trustedWorkspaces"`
	}
	if json.Unmarshal(data, &settings) != nil {
		return false
	}
	for _, trusted := range settings.TrustedWorkspaces {
		if filepath.Clean(trusted) == filepath.Clean(workspace) {
			return true
		}
	}
	return false
}

func queueAntigravityMessage(queue, id, content string) error {
	directory := filepath.Join(queue, id)
	if err := os.MkdirAll(directory, 0o700); err != nil {
		return err
	}
	path := filepath.Join(directory, fmt.Sprintf("%020d.msg", time.Now().UnixNano()))
	if err := os.WriteFile(path+".tmp", []byte(content), 0o600); err != nil {
		return err
	}
	return os.Rename(path+".tmp", path)
}

// deliverToAntigravity takes the conversation's presence lock, the same lock
// an agy process holds while it has the conversation open, so no agy process
// opens it while agy's print mode runs the turn. A second process running a
// turn of an open conversation forks its state, so a held lock queues the
// message instead.
func deliverToAntigravity(directory, binary, queue, address, content string, wait time.Duration) (bool, error) {
	row, ok := antigravityConversation(directory, address)
	if !ok || !antigravityID.MatchString(row.ID) {
		return false, fmt.Errorf("no Antigravity conversation at %s", address)
	}
	workspace := row.workspace()
	if !antigravityTrusted(directory, workspace) {
		return false, fmt.Errorf("%s runs in %q, which is not a trusted Antigravity workspace", address, workspace)
	}
	// The lock file is agy's; the router locks it but never creates or writes it.
	lock, err := os.Open(filepath.Join(directory, "presence", row.ID+".lock"))
	if errors.Is(err, os.ErrNotExist) {
		return true, queueAntigravityMessage(queue, row.ID, content)
	}
	if err != nil {
		return false, err
	}
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		lock.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) {
			return true, queueAntigravityMessage(queue, row.ID, content)
		}
		return false, fmt.Errorf("lock Antigravity conversation %s: %w", row.ID, err)
	}
	pending := TakeAntigravityMessages(queue, row.ID)
	restore := func() {
		for _, message := range pending {
			_ = queueAntigravityMessage(queue, row.ID, message)
		}
	}
	prompt := strings.Join(append(pending, content), "\n\n")
	command := exec.Command(binary, "--conversation", row.ID, "--output-format", "stream-json", "--print-timeout", "30m",
		"--settings", antigravityReplySettings, "-p", prompt)
	command.Dir = workspace
	command.Env = append(os.Environ(), "AGY_CLI_DISABLE_AUTO_UPDATE=true")
	var stderr bytes.Buffer
	command.Stderr = &stderr
	stdout, err := command.StdoutPipe()
	if err == nil {
		err = command.Start()
	}
	if err != nil {
		lock.Close()
		restore()
		return false, fmt.Errorf("start agy: %w", err)
	}
	started := make(chan error, 1)
	go func() {
		defer lock.Close()
		reader := bufio.NewReader(stdout)
		line, _ := reader.ReadBytes('\n')
		var event struct {
			Event string `json:"event"`
		}
		if json.Unmarshal(line, &event) == nil && event.Event == "init" {
			started <- nil
			_, _ = io.Copy(io.Discard, reader)
			if err := command.Wait(); err != nil {
				fmt.Fprintf(os.Stderr, "codex-mux: agy turn in %s: %v: %s\n", row.ID, err, lastLine(stderr.String()))
			}
			return
		}
		_, _ = io.Copy(io.Discard, reader)
		err := command.Wait()
		restore()
		started <- fmt.Errorf("agy did not start a turn in %s (%v): %s", row.ID, err, lastLine(stderr.String()))
	}()
	select {
	case err := <-started:
		return false, err
	case <-time.After(wait):
		return false, fmt.Errorf("agy has not started the turn in %s after %s; it may still run", row.ID, wait)
	}
}

func lastLine(text string) string {
	lines := strings.Split(strings.TrimSpace(text), "\n")
	return lines[len(lines)-1]
}
