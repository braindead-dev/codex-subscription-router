package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/b-nnett/codex-subscription-router/internal/control"
	"github.com/b-nnett/codex-subscription-router/internal/mux"
	"github.com/b-nnett/codex-subscription-router/internal/protocol"
	"github.com/b-nnett/codex-subscription-router/internal/state"
)

const defaultControlPort = 48123

// startupHandoff is how long a new connection waits for a multiplexer slot
// claimed just before it. The desktop's startup preflight claims the slot a
// moment before the chat connection starts and is ended right after its one
// read.
const startupHandoff = 10 * time.Second

// muxRoot is where the router keeps its state.
func muxRoot() string {
	if root := os.Getenv("CODEX_MUX_HOME"); root != "" {
		return root
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".codex-mux")
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintf(os.Stderr, "codex-mux: %v\n", err)
		os.Exit(1)
	}
}

func run() error {
	args := os.Args[1:]
	if len(args) == 1 && args[0] == "sessions-hook" {
		serveSessionHook(muxRoot(), os.Stdin, os.Stdout)
		return nil
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return fmt.Errorf("resolve home directory: %w", err)
	}
	root := muxRoot()
	if len(args) == 1 && args[0] == "sessions-mcp" {
		return serveSessionTools(root)
	}
	realExecutable, err := resolveRealExecutable()
	if err != nil {
		return err
	}
	if !isInteractiveAppServer(args) {
		return passthrough(realExecutable, args)
	}

	lock, err := acquireMultiplexerLock(root, startupHandoff)
	if err != nil {
		return err
	}
	if lock == nil {
		return passthrough(realExecutable, args)
	}
	defer lock.Close()
	primaryCodexHome := os.Getenv("CODEX_HOME")
	if primaryCodexHome == "" {
		primaryCodexHome = filepath.Join(home, ".codex")
	}
	store, err := state.Open(root, primaryCodexHome)
	if err != nil {
		return err
	}

	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	options := mux.Options{
		RealExecutable: realExecutable,
		RealArgs:       args,
		Environment:    os.Environ(),
		Store:          store,
		Output:         os.Stdout,
	}
	if path := os.Getenv("CODEX_MUX_TRACE"); path != "" {
		trace, traceErr := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
		if traceErr != nil {
			return fmt.Errorf("open trace: %w", traceErr)
		}
		defer trace.Close()
		options.Trace = trace
	}
	multiplexer, err := mux.New(options)
	if err != nil {
		return err
	}
	if err := multiplexer.Start(ctx); err != nil {
		return err
	}
	defer multiplexer.Close()

	token, err := loadOrCreateToken(root)
	if err != nil {
		return err
	}
	stopControl := func() {}
	listener, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", controlPort()))
	if err != nil {
		fmt.Fprintf(os.Stderr, "codex-mux: account UI unavailable: %v\n", err)
	} else {
		controlServer := control.New(
			listener.Addr().String(),
			token,
			root,
			state.ModelManagerURL(primaryCodexHome),
			multiplexer,
			os.Getenv("CODEX_MUX_UI_TESTS") == "1",
		)
		go func() {
			if serveErr := controlServer.Serve(listener); serveErr != nil && !errors.Is(serveErr, http.ErrServerClosed) {
				fmt.Fprintf(os.Stderr, "codex-mux: control server: %v\n", serveErr)
			}
		}()
		stopControl = func() {
			shutdownCtx, shutdownCancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer shutdownCancel()
			_ = controlServer.Shutdown(shutdownCtx)
		}
		defer stopControl()
	}

	lines := make(chan []byte)
	var readErr error
	go func() {
		defer close(lines)
		readErr = protocol.ReadLines(os.Stdin, func(line []byte) { lines <- line })
	}()
	for {
		select {
		case <-ctx.Done():
			// The desktop ends a connection with a signal and keeps its stdin
			// open, so the slot and control port are handed back here, before
			// the children shut down, for the connection that follows.
			stopControl()
			lock.Close()
			return nil
		case line, ok := <-lines:
			if !ok {
				cancel()
				return readErr
			}
			message, parseErr := protocol.Parse(line)
			if parseErr != nil {
				fmt.Fprintf(os.Stderr, "codex-mux: ignore invalid client JSON: %v\n", parseErr)
				continue
			}
			multiplexer.HandleClient(message)
		}
	}
}

// acquireMultiplexerLock claims the one multiplexer slot for a state root.
// Plugin runtimes the desktop starts reach Codex through CODEX_CLI_PATH,
// which is this wrapper, and ask it for an app-server of their own. Only the
// desktop's connection may multiplex: a second multiplexer would start a
// second live app-server on every subscription's home. When the slot is
// taken the caller gets nil and hands the request to the real binary on the
// account its environment already names. A slot claimed less than handoff
// ago belongs to a connection the desktop is about to end, so the caller
// waits that long for it first.
func acquireMultiplexerLock(root string, handoff time.Duration) (*os.File, error) {
	if err := os.MkdirAll(root, 0o700); err != nil {
		return nil, fmt.Errorf("create state root: %w", err)
	}
	path := filepath.Join(root, "multiplexer.lock")
	lock, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, fmt.Errorf("open multiplexer lock: %w", err)
	}
	for {
		err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if err == nil {
			now := time.Now()
			_ = os.Chtimes(path, now, now)
			return lock, nil
		}
		if !errors.Is(err, syscall.EWOULDBLOCK) {
			lock.Close()
			return nil, fmt.Errorf("lock multiplexer slot: %w", err)
		}
		info, statErr := lock.Stat()
		if statErr != nil || time.Since(info.ModTime()) >= handoff {
			lock.Close()
			return nil, nil
		}
		time.Sleep(50 * time.Millisecond)
	}
}

func controlPort() int {
	if parsed, err := strconv.Atoi(os.Getenv("CODEX_MUX_CONTROL_PORT")); err == nil && parsed > 0 && parsed <= 65535 {
		return parsed
	}
	return defaultControlPort
}

func resolveRealExecutable() (string, error) {
	if configured := os.Getenv("CODEX_MUX_REAL_CODEX"); configured != "" {
		return configured, nil
	}
	executable, err := os.Executable()
	if err != nil {
		return "", fmt.Errorf("resolve wrapper executable: %w", err)
	}
	realExecutable := filepath.Join(filepath.Dir(executable), "codex.real")
	if _, err := os.Stat(realExecutable); err != nil {
		return "", fmt.Errorf("find bundled codex.real: %w", err)
	}
	return realExecutable, nil
}

// isInteractiveAppServer reports whether the arguments start an app-server
// session. Since build 21828 the desktop reads its startup requirements with
// a one-shot `app-server --print-startup-config` that prints JSON and exits;
// it must reach the real binary, or the desktop pauses on "Organization
// settings could not be loaded".
func isInteractiveAppServer(args []string) bool {
	for index, argument := range args {
		if argument != "app-server" {
			continue
		}
		if index+1 < len(args) {
			switch args[index+1] {
			case "daemon", "proxy", "generate-ts", "generate-json-schema", "help":
				return false
			}
		}
		for _, option := range args[index+1:] {
			if option == "--print-startup-config" {
				return false
			}
		}
		return true
	}
	return false
}

func passthrough(realExecutable string, args []string) error {
	command := exec.Command(realExecutable, args...)
	command.Stdin = os.Stdin
	command.Stdout = os.Stdout
	command.Stderr = os.Stderr
	command.Env = os.Environ()
	if err := command.Run(); err != nil {
		var exitError *exec.ExitError
		if errors.As(err, &exitError) {
			os.Exit(exitError.ExitCode())
		}
		return err
	}
	return nil
}

func loadOrCreateToken(root string) (string, error) {
	if configured := os.Getenv("CODEX_MUX_CONTROL_TOKEN"); configured != "" {
		return validateControlToken(configured)
	}
	path := filepath.Join(root, "control-token")
	if data, err := os.ReadFile(path); err == nil {
		token, validateErr := validateControlToken(string(data))
		if validateErr != nil {
			return "", fmt.Errorf("read control token: %w", validateErr)
		}
		if chmodErr := os.Chmod(path, 0o600); chmodErr != nil {
			return "", fmt.Errorf("secure control token: %w", chmodErr)
		}
		return token, nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return "", fmt.Errorf("read control token: %w", err)
	}
	bytes := make([]byte, 32)
	if _, err := rand.Read(bytes); err != nil {
		return "", fmt.Errorf("generate control token: %w", err)
	}
	token := hex.EncodeToString(bytes)
	if err := os.WriteFile(path, []byte(token), 0o600); err != nil {
		return "", fmt.Errorf("write control token: %w", err)
	}
	return token, nil
}

func validateControlToken(value string) (string, error) {
	token := strings.TrimSpace(value)
	decoded, err := hex.DecodeString(token)
	if err != nil || len(decoded) != 32 {
		return "", errors.New("control token must be exactly 32 random bytes encoded as hexadecimal")
	}
	return token, nil
}
