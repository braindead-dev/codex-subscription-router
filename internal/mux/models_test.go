package mux

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/b-nnett/codex-subscription-router/internal/state"
)

func TestModelSupportGatesOnlyNativeModels(t *testing.T) {
	root := t.TempDir()
	store, err := state.Open(filepath.Join(root, "mux"), filepath.Join(root, "primary"))
	if err != nil {
		t.Fatal(err)
	}
	work, err := store.AddAccount("Work")
	if err != nil {
		t.Fatal(err)
	}
	later := time.Now().Add(time.Hour)
	m := &Multiplexer{store: store, modelsCache: map[string]modelCatalog{
		"primary": {names: map[string]string{"gpt-6-astra": "GPT-6-Astra", "gpt-daybreak-blue-latest": "Daybreak Blue"}, expiresAt: later},
		work.ID:   {names: map[string]string{"gpt-6-astra": "GPT-6-Astra"}, expiresAt: later},
	}}
	ctx := context.Background()

	daybreak := m.modelSupportFor(ctx, "gpt-daybreak-blue-latest")
	if !daybreak.native || daybreak.supportsAccount(work.ID) || !daybreak.supportsAccount("primary") {
		t.Fatalf("expected Daybreak to be limited to primary, got %#v", daybreak)
	}
	want := "Daybreak Blue is only available on Primary, but this chat runs on Work. Start a new chat to use it."
	if got := daybreak.message("Work"); got != want {
		t.Fatalf("message %q, want %q", got, want)
	}
	if astra := m.modelSupportFor(ctx, "gpt-6-astra"); !astra.native || len(astra.unsupported) != 0 {
		t.Fatalf("expected Astra on every account, got %#v", astra)
	}
	if proxied := m.modelSupportFor(ctx, "combo/grok-4.6"); proxied.native || len(proxied.unsupported) != 0 {
		t.Fatalf("expected a proxied model to pass through ungated, got %#v", proxied)
	}
	if none := m.modelSupportFor(ctx, ""); none.native {
		t.Fatal("expected no gating without a model")
	}
	if got := modelFromParams(json.RawMessage(`{"threadId":"t","model":"gpt-6-astra"}`)); got != "gpt-6-astra" {
		t.Fatalf("modelFromParams returned %q", got)
	}
	if got := modelFromParams(json.RawMessage(`{"threadId":"t","model":null}`)); got != "" {
		t.Fatalf("expected a null model to be ignored, got %q", got)
	}
}

func TestModelsVersionComesFromBackend(t *testing.T) {
	for _, agent := range []string{"Codex Desktop/0.178.0-alpha.5 (Mac OS 26.6.0; arm64)", "codex_cli_rs/0.177.1"} {
		t.Run(agent, func(t *testing.T) {
			m := &Multiplexer{modelsCache: map[string]modelCatalog{"primary": {names: map[string]string{"old": "Old"}}}}
			payload, _ := json.Marshal(map[string]string{"userAgent": agent})
			m.recordModelsVersion(payload)
			if m.modelsVersion == "" || len(m.modelsCache) != 0 {
				t.Fatalf("version not refreshed: %q %#v", m.modelsVersion, m.modelsCache)
			}
			m.modelsCache["primary"] = modelCatalog{names: map[string]string{"fresh": "Fresh"}}
			m.recordModelsVersion(payload)
			if len(m.modelsCache) != 1 {
				t.Fatal("unchanged version discarded cache")
			}
		})
	}
	for _, payload := range []string{`{`, `{}`, `{"userAgent":"Mac OS 26.6.0"}`, `{"userAgent":"Codex Desktop/0.178.0&extra=1"}`} {
		m := &Multiplexer{}
		m.recordModelsVersion(json.RawMessage(payload))
		if m.modelsVersion != "" {
			t.Fatalf("accepted invalid runtime version from %s", payload)
		}
	}
}

type modelsTransport func(*http.Request) (*http.Response, error)

func (f modelsTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestAccountModelsUsesRuntimeVersionAndCachesPerAccount(t *testing.T) {
	home := t.TempDir()
	if err := os.WriteFile(filepath.Join(home, "auth.json"), []byte(`{"tokens":{"access_token":"test-token","account_id":"test-account"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	calls := 0
	m := &Multiplexer{modelsCache: make(map[string]modelCatalog), profileClient: &http.Client{Transport: modelsTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.Query().Get("client_version") != "0.178.0-alpha.5" {
			t.Errorf("wrong runtime version: %s", r.URL)
		}
		if r.Header.Get("Authorization") != "Bearer test-token" || r.Header.Get("ChatGPT-Account-ID") != "test-account" {
			t.Error("missing account authentication")
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"models":[{"slug":"gpt-6.3-astra","display_name":"GPT-6.3 Astra"}]}`)), Header: make(http.Header)}, nil
	})}}
	account := state.Account{ID: "primary", CodexHome: home}
	if _, ok := m.accountModels(context.Background(), account); ok || calls != 0 {
		t.Fatal("queried catalog before runtime version was known")
	}
	m.recordModelsVersion(json.RawMessage(`{"userAgent":"Codex Desktop/0.178.0-alpha.5 (Mac OS)"}`))
	for range 2 {
		names, ok := m.accountModels(context.Background(), account)
		if !ok || names["gpt-6.3-astra"] != "GPT-6.3 Astra" {
			t.Fatalf("Astra missing: %#v", names)
		}
	}
	if calls != 1 {
		t.Fatalf("expected cached catalog, got %d requests", calls)
	}
	account.ID = "secondary"
	if _, ok := m.accountModels(context.Background(), account); !ok || calls != 2 {
		t.Fatal("account catalogs were conflated")
	}
}
