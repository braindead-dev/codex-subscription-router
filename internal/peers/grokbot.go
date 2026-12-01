package peers

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/pbkdf2"
	"crypto/rand"
	"crypto/sha1"
	"encoding/base32"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Grok Bot keeps each chat on its server. The desktop app caches the bot list
// and the chats it has opened as JSON blobs whose file names are the
// lowercase, unpadded base32 of a key such as
// "sand.client.slice.account.<account>.transcript.replicas.<bot id>".
const grokBotPrefix = "grokbot:"

// GrokBotSessions lists the Grok Bot bots this Mac has cached.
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

// GrokBotSend posts text to the Grok Bot bot at address through the same
// backend call the desktop app makes, so the bot receives it as a user
// message. The app's own access token is read from its secret store (the
// running app keeps it fresh) and the backend's request checksum is rebuilt
// from the app's machine id; no part of the app's window is touched.
func GrokBotSend(address, text string) error {
	id, ok := strings.CutPrefix(address, grokBotPrefix)
	if !ok || id == "" {
		return fmt.Errorf("%q is not a Grok Bot address", address)
	}
	key, err := grokBotStorageKey()
	if err != nil {
		return err
	}
	machineID, token, err := grokBotCredentials(key)
	if err != nil {
		return err
	}
	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	body, err := json.Marshal(map[string]string{
		"agentId":   id,
		"messageId": hex.EncodeToString(nonce),
		"text":      text,
		"sentAtMs":  strconv.FormatInt(time.Now().UnixMilli(), 10),
	})
	if err != nil {
		return err
	}
	req, err := http.NewRequest(http.MethodPost, "https://api2.cursor.sh/aiserver.v1.GrokBotService/SendGrokBotUserMessage", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("authorization", "Bearer "+token)
	req.Header.Set("content-type", "application/json")
	req.Header.Set("connect-protocol-version", "1")
	req.Header.Set("x-cursor-checksum", grokBotChecksum(machineID))
	req.Header.Set("x-ghost-mode", "false")
	resp, err := (&http.Client{Timeout: 30 * time.Second}).Do(req)
	if err != nil {
		return fmt.Errorf("send to Grok Bot: %w", err)
	}
	defer resp.Body.Close()
	payload, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("Grok Bot refused the message (%d): %s", resp.StatusCode, strings.TrimSpace(string(payload)))
	}
	var result struct {
		Dispatched bool `json:"dispatched"`
	}
	if json.Unmarshal(payload, &result) == nil && !result.Dispatched {
		return fmt.Errorf("Grok Bot did not dispatch the message: %s", strings.TrimSpace(string(payload)))
	}
	return nil
}

// grokBotStorageKey derives the AES key the Grok Bot app uses for its secret
// store from the key it keeps in the login keychain.
func grokBotStorageKey() ([]byte, error) {
	out, err := exec.Command("security", "find-generic-password", "-s", "Grok Bot Safe Storage", "-a", "Grok Bot Key", "-w").Output()
	if err != nil {
		return nil, fmt.Errorf("read the Grok Bot keychain key (open the Grok Bot app at least once): %w", err)
	}
	return pbkdf2.Key(sha1.New, strings.TrimSpace(string(out)), []byte("saltysalt"), 1003, 16)
}

// grokBotCredentials reads the app's current machine id and active-account
// access token from sand-secrets.json.
func grokBotCredentials(key []byte) (machineID, token string, err error) {
	data, err := os.ReadFile(filepath.Join(filepath.Dir(grokBotDirectory()), "sand-secrets.json"))
	if err != nil {
		return "", "", fmt.Errorf("read Grok Bot secrets: %w", err)
	}
	var secrets struct {
		MachineID string `json:"cursor-machine-id"`
		Accounts  string `json:"cursor-accounts"`
	}
	if err := json.Unmarshal(data, &secrets); err != nil {
		return "", "", err
	}
	machineID, err = grokBotDecrypt(secrets.MachineID, key)
	if err != nil {
		return "", "", fmt.Errorf("decrypt Grok Bot machine id: %w", err)
	}
	var accounts struct {
		Active   string `json:"active"`
		Accounts map[string]struct {
			AccessToken string `json:"cursor-access-token"`
		} `json:"accounts"`
	}
	if err := json.Unmarshal([]byte(secrets.Accounts), &accounts); err != nil {
		return "", "", fmt.Errorf("parse Grok Bot accounts: %w", err)
	}
	account, ok := accounts.Accounts[accounts.Active]
	if !ok {
		return "", "", fmt.Errorf("no signed-in Grok Bot account")
	}
	token, err = grokBotDecrypt(account.AccessToken, key)
	if err != nil {
		return "", "", fmt.Errorf("decrypt Grok Bot access token: %w", err)
	}
	return machineID, token, nil
}

// grokBotDecrypt returns the plaintext of a stored secret, whether it is tagged
// plaintext or is an Electron safeStorage ("v10") blob encrypted with key.
func grokBotDecrypt(value string, key []byte) (string, error) {
	if plain, ok := strings.CutPrefix(value, "plaintext:v1:"); ok {
		return plain, nil
	}
	value = strings.TrimPrefix(value, "scoped:v1:")
	blob, err := base64.StdEncoding.DecodeString(value)
	if err != nil {
		return "", err
	}
	if len(blob) < 3+aes.BlockSize || string(blob[:3]) != "v10" {
		return "", fmt.Errorf("not a safeStorage blob")
	}
	ciphertext := blob[3:]
	if len(ciphertext)%aes.BlockSize != 0 {
		return "", fmt.Errorf("truncated safeStorage blob")
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return "", err
	}
	plaintext := make([]byte, len(ciphertext))
	cipher.NewCBCDecrypter(block, bytes.Repeat([]byte{' '}, aes.BlockSize)).CryptBlocks(plaintext, ciphertext)
	pad := int(plaintext[len(plaintext)-1])
	if pad <= 0 || pad > aes.BlockSize || pad > len(plaintext) {
		return "", fmt.Errorf("bad safeStorage padding")
	}
	return string(plaintext[:len(plaintext)-pad]), nil
}

// grokBotChecksum rebuilds the x-cursor-checksum the backend expects: an
// obfuscated six-byte timestamp, base64url, followed by the machine id.
func grokBotChecksum(machineID string) string {
	t := time.Now().UnixMilli() / 1_000_000
	stamp := []byte{byte(t >> 40), byte(t >> 32), byte(t >> 24), byte(t >> 16), byte(t >> 8), byte(t)}
	seed := byte(165)
	for i := range stamp {
		stamp[i] = (stamp[i] ^ seed) + byte(i)
		seed = stamp[i]
	}
	return base64.RawURLEncoding.EncodeToString(stamp) + machineID
}
