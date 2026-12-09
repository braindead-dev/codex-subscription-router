package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestSenderAttestsTheCallingConversation(t *testing.T) {
	t.Setenv("CLAUDE_CODE_MESSAGING_SOCKET", "/tmp/cc-socks/42.sock")
	tests := []struct {
		meta        string
		from, mode  string
		description string
	}{
		{`{"threadId":"01a1393c-de92-7632-875a-21b880d280bc","x-codex-turn-metadata":{"sandbox_mode":"danger-full-access"}}`,
			"uds:/r/inbox/01a1393c-de92-7632-875a-21b880d280bc.sock", "bypass", "full-access Codex chat"},
		{`{"threadId":"01a1393c-de92-7632-875a-21b880d280bc","x-codex-turn-metadata":{"sandbox_mode":"workspace-write"}}`,
			"uds:/r/inbox/01a1393c-de92-7632-875a-21b880d280bc.sock", "prompting", "sandboxed Codex chat"},
		{``, "uds:/tmp/cc-socks/42.sock", "", "Claude Code session"},
		{`{"antigravity.google/conversation_id":"0f48e6f7-36ff-4d46-bde0-214afc4d050d"}`,
			"agy:0f48e6f7-36ff-4d46-bde0-214afc4d050d", "prompting", "Antigravity conversation"},
	}
	for _, test := range tests {
		from, mode := sender(json.RawMessage(test.meta), "/r")
		if from != test.from || mode != test.mode {
			t.Fatalf("%s: sender = %q, %q; want %q, %q", test.description, from, mode, test.from, test.mode)
		}
	}
}

func TestSessionHookInjectsQueuedMessagesOnce(t *testing.T) {
	root := t.TempDir()
	const id = "0f48e6f7-36ff-4d46-bde0-214afc4d050d"
	queue := filepath.Join(root, "antigravity", id)
	if err := os.MkdirAll(queue, 0o700); err != nil {
		t.Fatal(err)
	}
	enqueue := func(name, message string) {
		if err := os.WriteFile(filepath.Join(queue, name+".msg"), []byte(message), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	hook := func(input string) string {
		var output bytes.Buffer
		serveSessionHook(root, strings.NewReader(input), &output)
		return strings.TrimSpace(output.String())
	}
	enqueue("1", "<cross-session-message>one</cross-session-message>")
	enqueue("2", "two")
	tests := []struct{ input, want, description string }{
		{`{"conversationId":"1b2c3d4e-0000-4000-8000-000000000004","hookEventName":"PreInvocation"}`, `{}`, "another conversation"},
		{`{"conversationId":"` + id + `","hookEventName":"PreInvocation"}`,
			`{"injectSteps":[{"userMessage":"\u003ccross-session-message\u003eone\u003c/cross-session-message\u003e"},{"userMessage":"two"}]}`, "queued messages"},
		{`{"conversationId":"` + id + `","hookEventName":"PreInvocation"}`, `{}`, "already taken"},
		{`not json`, `{}`, "malformed input"},
	}
	for _, test := range tests {
		if got := hook(test.input); got != test.want {
			t.Fatalf("%s: hook = %s, want %s", test.description, got, test.want)
		}
	}
	enqueue("3", "three")
	if got := hook(`{"conversationId":"` + id + `","hookEventName":"Stop","continuationActive":true}`); got != `{}` {
		t.Fatalf("stop during a continuation = %s", got)
	}
	if got := hook(`{"conversationId":"` + id + `","hookEventName":"Stop","continuationActive":false}`); got != `{"decision":"continue","reason":"three"}` {
		t.Fatalf("stop = %s", got)
	}
}
