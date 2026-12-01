package peers

import (
	"encoding/base32"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

// Grok Bot keeps each chat on its server. The desktop app caches the bot list
// and the chats it has opened as JSON blobs whose file names are the
// lowercase, unpadded base32 of a key such as
// "sand.client.slice.account.<account>.transcript.replicas.<bot id>".
const grokBotPrefix = "grokbot:"

// GrokBotSessions lists the Grok Bot bots this Mac has cached. They can be
// read, not messaged.
func GrokBotSessions() []Session {
	return grokBotSessions(grokBotDirectory())
}

// GrokBotTranscript returns the last limit messages of the Grok Bot bot at
// address, from the copy the app cached when the chat was last open.
func GrokBotTranscript(address string, limit int) ([]Message, error) {
	return grokBotTranscript(grokBotDirectory(), address, limit)
}

// IsGrokBot reports whether address names a Grok Bot bot.
func IsGrokBot(address string) bool {
	return strings.HasPrefix(address, grokBotPrefix)
}

func grokBotDirectory() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, "Library", "Application Support", "Grok Bot", "sand-client-persistence")
}

// grokBotBlobs maps each cached key to its file.
func grokBotBlobs(directory string) map[string]string {
	entries, _ := os.ReadDir(directory)
	blobs := make(map[string]string, len(entries))
	for _, entry := range entries {
		name, ok := strings.CutSuffix(entry.Name(), ".blob")
		if !ok {
			continue
		}
		key, err := base32.StdEncoding.WithPadding(base32.NoPadding).DecodeString(strings.ToUpper(name))
		if err != nil {
			continue
		}
		blobs[string(key)] = filepath.Join(directory, entry.Name())
	}
	return blobs
}

func readBlob(path string, value any) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(data, &struct {
		Value any `json:"value"`
	}{value})
}

func grokBotSessions(directory string) []Session {
	var sessions []Session
	for key, path := range grokBotBlobs(directory) {
		if !strings.HasSuffix(key, ".roster.last-roster") {
			continue
		}
		var roster struct {
			Rows []struct {
				ID                   string          `json:"id"`
				Name                 string          `json:"name"`
				LastActivityAt       int64           `json:"lastActivityAt"`
				AwaitingUserResponse json.RawMessage `json:"awaitingUserResponse"`
				IsRemovedFromSidebar bool            `json:"isRemovedFromSidebar"`
				LastEntry            struct {
					Text string `json:"text"`
				} `json:"lastEntry"`
			} `json:"rows"`
		}
		if readBlob(path, &roster) != nil {
			continue
		}
		for _, row := range roster.Rows {
			if row.ID == "" || row.IsRemovedFromSidebar {
				continue
			}
			status := "idle"
			if len(row.AwaitingUserResponse) > 0 && string(row.AwaitingUserResponse) != "null" {
				status = "waiting for you"
			}
			sessions = append(sessions, Session{Address: grokBotPrefix + row.ID, Name: row.Name, Kind: "grokbot", Status: status, Topic: row.LastEntry.Text, UpdatedAt: row.LastActivityAt})
		}
	}
	return sessions
}

func grokBotTranscript(directory, address string, limit int) ([]Message, error) {
	id, ok := strings.CutPrefix(address, grokBotPrefix)
	if !ok || id == "" {
		return nil, fmt.Errorf("%q is not a Grok Bot address", address)
	}
	var path string
	for key, candidate := range grokBotBlobs(directory) {
		if strings.HasSuffix(key, ".transcript.replicas."+id) {
			path = candidate
		}
	}
	if path == "" {
		return nil, fmt.Errorf("this Mac has no copy of Grok Bot chat %s; open it once in the Grok Bot app", id)
	}
	var replica struct {
		Entries []struct {
			Kind     string `json:"kind"`
			Seq      int64  `json:"seq"`
			Role     string `json:"role"`
			Content  string `json:"content"`
			FileName string `json:"file_name"`
			Message  struct {
				Type    string `json:"type"`
				Content string `json:"content"`
				Title   string `json:"title"`
				Widget  struct {
					Prompt string `json:"prompt"`
				} `json:"widget"`
				Draft struct {
					Target string `json:"target"`
					Body   string `json:"body"`
				} `json:"draft"`
			} `json:"message"`
			RespondedValue string `json:"respondedValue"`
		} `json:"entries"`
	}
	if err := readBlob(path, &replica); err != nil {
		return nil, fmt.Errorf("read Grok Bot chat %s: %w", id, err)
	}
	entries := replica.Entries
	sort.SliceStable(entries, func(i, j int) bool { return entries[i].Seq < entries[j].Seq })
	var messages []Message
	add := func(role, text string) {
		if text = strings.TrimSpace(text); text != "" {
			messages = append(messages, Message{Role: role, Text: text})
		}
	}
	for _, entry := range entries {
		switch entry.Kind {
		case "message":
			if entry.Role == "user" || entry.Role == "assistant" {
				add(entry.Role, entry.Content)
			}
		case "user-attachment":
			add("user", "[attached "+entry.FileName+"]")
		case "send-message":
			switch entry.Message.Type {
			case "text":
				add("assistant", entry.Message.Content)
			case "widget":
				add("assistant", entry.Message.Widget.Prompt)
				add("user", entry.RespondedValue)
			case "slack-draft":
				add("assistant", "[Slack draft to "+entry.Message.Draft.Target+"] "+entry.Message.Draft.Body)
			case "cursor-agent":
				add("assistant", "[started cloud agent: "+entry.Message.Title+"]")
			}
		}
	}
	if len(messages) > limit {
		messages = messages[len(messages)-limit:]
	}
	return messages, nil
}
