package peers

import (
	"encoding/base32"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func writeGrokBotBlob(t *testing.T, directory, key, value string) {
	t.Helper()
	name := strings.ToLower(base32.StdEncoding.WithPadding(base32.NoPadding).EncodeToString([]byte(key))) + ".blob"
	if err := os.WriteFile(filepath.Join(directory, name), []byte(`{"schemaVersion":1,"value":`+value+`}`), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestGrokBotSessionsAndTranscriptReadTheAppCache(t *testing.T) {
	directory := t.TempDir()
	const account = "sand.client.slice.account.grok%7Cuser_1"
	writeGrokBotBlob(t, directory, account+".roster.last-roster", `{"rows":[
		{"id":"bot-1","name":"sourcer","lastActivityAt":2000,"awaitingUserResponse":null,"lastEntry":{"text":"one file per candidate"}},
		{"id":"bot-2","name":"gone","isRemovedFromSidebar":true}]}`)
	writeGrokBotBlob(t, directory, account+".transcript.replicas.bot-1", `{"entries":[
		{"kind":"send-message","seq":3,"message":{"type":"cursor-agent","title":"Seed hiring CRM"}},
		{"kind":"send-message","seq":1,"message":{"type":"widget","widget":{"prompt":"What first?"}},"respondedValue":"find engineers"},
		{"kind":"message","seq":2,"role":"user","content":"use GitHub"},
		{"kind":"event","seq":4,"event":{"type":"automation-changed"}},
		{"kind":"send-message","seq":5,"message":{"type":"text","content":"Done."}}]}`)

	sessions := grokBotSessions(directory)
	want := []Session{{Address: "grokbot:bot-1", Name: "sourcer", Kind: "grokbot", Status: "idle", Topic: "one file per candidate", UpdatedAt: 2000}}
	if !reflect.DeepEqual(sessions, want) {
		t.Fatalf("sessions = %+v", sessions)
	}
	messages, err := grokBotTranscript(directory, "grokbot:bot-1", 4)
	if err != nil {
		t.Fatal(err)
	}
	wantMessages := []Message{
		{Role: "user", Text: "find engineers"},
		{Role: "user", Text: "use GitHub"},
		{Role: "assistant", Text: "[started cloud agent: Seed hiring CRM]"},
		{Role: "assistant", Text: "Done."},
	}
	if !reflect.DeepEqual(messages, wantMessages) {
		t.Fatalf("messages = %+v", messages)
	}
	if _, err := grokBotTranscript(directory, "grokbot:bot-2", 10); err == nil || !strings.Contains(err.Error(), "open it once") {
		t.Fatalf("uncached chat error = %v", err)
	}
}
