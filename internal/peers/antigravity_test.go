package peers

import (
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"
)

const (
	agyOpen   = "0f48e6f7-36ff-4d46-bde0-214afc4d050d"
	agyClosed = "1b2c3d4e-0000-4000-8000-000000000002"
	agyBusy   = "1b2c3d4e-0000-4000-8000-000000000003"
)

// antigravityState builds an agy state directory whose conversations run in
// the given workspaces, trusting only the first.
func antigravityState(t *testing.T, trusted, untrusted string) string {
	t.Helper()
	directory := t.TempDir()
	if err := os.MkdirAll(filepath.Join(directory, "presence"), 0o700); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{agyOpen, agyBusy} {
		if err := os.WriteFile(filepath.Join(directory, "presence", id+".lock"), nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	schema := `CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
		last_modified_time TEXT, workspace_uris TEXT, status TEXT, nesting_depth INT, killed INT);
	INSERT INTO conversation_summaries VALUES
		('` + agyOpen + `', 'Fix the bug', 'secret text', 4, '2026-12-09 18:14:52.87864+00:00', '["file://` + trusted + `"]', 'CASCADE_RUN_STATUS_IDLE', 0, 0),
		('` + agyClosed + `', '', 'secret text', 2, '2026-12-08 10:00:00+00:00', '["file://` + untrusted + `"]', 'CASCADE_RUN_STATUS_IDLE', 0, 0),
		('` + agyBusy + `', 'Working', '', 9, '2026-12-09 19:00:00+00:00', '["file://` + trusted + `"]', 'CASCADE_RUN_STATUS_RUNNING', 0, 0),
		('1b2c3d4e-0000-4000-8000-000000000004', 'subagent', '', 1, '2026-12-09 20:00:00+00:00', '[]', 'CASCADE_RUN_STATUS_IDLE', 1, 0),
		('1b2c3d4e-0000-4000-8000-000000000005', 'killed', '', 1, '2026-12-09 20:00:00+00:00', '[]', 'CASCADE_RUN_STATUS_IDLE', 0, 1);`
	if output, err := exec.Command("/usr/bin/sqlite3", filepath.Join(directory, "conversation_summaries.db"), schema).CombinedOutput(); err != nil {
		t.Fatalf("create database: %v: %s", err, output)
	}
	settings := `{"trustedWorkspaces":["` + trusted + `"]}`
	if err := os.WriteFile(filepath.Join(directory, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	return directory
}

// holdPresence opens a conversation the way a running agy process does.
func holdPresence(t *testing.T, directory, id string) *os.File {
	t.Helper()
	lock, err := os.Open(filepath.Join(directory, "presence", id+".lock"))
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { lock.Close() })
	return lock
}

func TestAntigravitySessionsAndTranscriptReadAgyState(t *testing.T) {
	directory := antigravityState(t, "/work/trusted", "/work/other")
	holdPresence(t, directory, agyOpen)
	if err := os.WriteFile(filepath.Join(directory, "presence", agyClosed+".lock"), nil, 0o600); err != nil {
		t.Fatal(err)
	}

	want := []Session{
		{Address: "agy:" + agyBusy, Name: "Working", Kind: "antigravity", Status: "busy", CWD: "/work/trusted", UpdatedAt: 1796842800000, SessionID: agyBusy},
		{Address: "agy:" + agyOpen, Name: "Fix the bug", Kind: "antigravity", Status: "live", CWD: "/work/trusted", UpdatedAt: 1796840092878, SessionID: agyOpen},
		{Address: "agy:" + agyClosed, Name: "Antigravity 1b2c3d4e", Kind: "antigravity", Status: "idle", CWD: "/work/other", UpdatedAt: 1796724000000, SessionID: agyClosed},
	}
	if got := antigravitySessions(directory); !reflect.DeepEqual(got, want) {
		t.Fatalf("sessions = %+v", got)
	}

	logs := filepath.Join(directory, "brain", agyOpen, ".system_generated", "logs")
	if err := os.MkdirAll(logs, 0o700); err != nil {
		t.Fatal(err)
	}
	transcript := `{"step_index":0,"source":"USER_EXPLICIT","type":"USER_INPUT","content":"<USER_REQUEST>\nfix the bug\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: now.\n</ADDITIONAL_METADATA>"}
{"step_index":1,"source":"SYSTEM","type":"SYSTEM_MESSAGE","content":"settings changed"}
{"step_index":2,"source":"MODEL","type":"PLANNER_RESPONSE","content":"","tool_calls":[{"name":"run_command"}]}
{"step_index":3,"source":"MODEL","type":"GENERIC","content":"command output"}
{"step_index":4,"source":"MODEL","type":"PLANNER_RESPONSE","content":"Fixed."}
`
	if err := os.WriteFile(filepath.Join(logs, "transcript.jsonl"), []byte(transcript), 0o600); err != nil {
		t.Fatal(err)
	}
	got, err := antigravityTranscript(directory, "agy:"+agyOpen, 20)
	if err != nil {
		t.Fatal(err)
	}
	if wantMessages := []Message{{Role: "user", Text: "fix the bug"}, {Role: "assistant", Text: "Fixed."}}; !reflect.DeepEqual(got, wantMessages) {
		t.Fatalf("messages = %+v", got)
	}
	if _, err := antigravityTranscript(directory, "agy:../../etc", 20); err == nil {
		t.Fatal("transcript read outside the brain directory")
	}
}

func TestDeliverToAntigravityRunsIdleTurnsAndQueuesForOpenOnes(t *testing.T) {
	workspace := t.TempDir()
	directory := antigravityState(t, workspace, "/work/other")
	queue := filepath.Join(t.TempDir(), "antigravity")
	binary := filepath.Join(t.TempDir(), "agy")
	script := "#!/bin/sh\nprintf '%s\\n' \"$PWD\" \"$@\" > \"$0.args\"\necho '{\"event\":\"init\"}'\n"
	if err := os.WriteFile(binary, []byte(script), 0o700); err != nil {
		t.Fatal(err)
	}

	lock := holdPresence(t, directory, agyOpen)
	queued, err := deliverToAntigravity(directory, binary, queue, "agy:"+agyOpen, "first", 10*time.Second)
	if err != nil || !queued {
		t.Fatalf("delivery to an open conversation = %v, %v; want queued", queued, err)
	}
	if _, err := os.Stat(binary + ".args"); err == nil {
		t.Fatal("print mode ran on a conversation an agy process has open")
	}
	lock.Close()

	queued, err = deliverToAntigravity(directory, binary, queue, "agy:"+agyOpen, "second", 10*time.Second)
	if err != nil || queued {
		t.Fatalf("delivery to a closed conversation = %v, %v; want a turn", queued, err)
	}
	args, err := os.ReadFile(binary + ".args")
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSuffix(string(args), "\n"), "\n")
	resolved, _ := filepath.EvalSymlinks(workspace)
	if cwd, _ := filepath.EvalSymlinks(lines[0]); cwd != resolved {
		t.Fatalf("agy ran in %q, want %q", lines[0], workspace)
	}
	want := []string{"--conversation", agyOpen, "--output-format", "stream-json", "--print-timeout", "30m", "--settings", antigravityReplySettings, "-p", "first", "", "second"}
	if !reflect.DeepEqual(lines[1:], want) {
		t.Fatalf("agy args = %q", lines[1:])
	}
	if pending := TakeAntigravityMessages(queue, agyOpen); len(pending) != 0 {
		t.Fatalf("queued messages left after the turn: %q", pending)
	}

	if _, err := deliverToAntigravity(directory, binary, queue, "agy:"+agyClosed, "hi", 10*time.Second); err == nil || !strings.Contains(err.Error(), "not a trusted") {
		t.Fatalf("delivery into an untrusted workspace = %v", err)
	}
	missing := filepath.Join(directory, "presence", agyOpen+".lock")
	if err := os.Rename(missing, missing+".away"); err != nil {
		t.Fatal(err)
	}
	os.Remove(binary + ".args")
	if queued, err := deliverToAntigravity(directory, binary, queue, "agy:"+agyOpen, "nolock", 10*time.Second); err != nil || !queued {
		t.Fatalf("delivery without agy's lock file = %v, %v; want queued", queued, err)
	}
	if _, err := os.Stat(missing); !os.IsNotExist(err) {
		t.Fatal("the router created a presence lock file in Antigravity's state")
	}
	if _, err := os.Stat(binary + ".args"); err == nil {
		t.Fatal("print mode ran without the conversation's presence lock")
	}
	TakeAntigravityMessages(queue, agyOpen)
	if err := os.Rename(missing+".away", missing); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(binary, []byte("#!/bin/sh\necho 'conversation not found' >&2\nexit 3\n"), 0o700); err != nil {
		t.Fatal(err)
	}
	if _, err := deliverToAntigravity(directory, binary, queue, "agy:"+agyOpen, "third", 10*time.Second); err == nil || !strings.Contains(err.Error(), "conversation not found") {
		t.Fatalf("failed turn error = %v", err)
	}
}
