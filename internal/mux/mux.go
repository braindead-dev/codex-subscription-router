package mux

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/b-nnett/codex-subscription-router/internal/backend"
	"github.com/b-nnett/codex-subscription-router/internal/protocol"
	"github.com/b-nnett/codex-subscription-router/internal/state"
)

const requestTimeout = 30 * time.Second

type Options struct {
	RealExecutable string
	RealArgs       []string
	Environment    []string
	Store          *state.Store
	Output         io.Writer
	// Trace, when set, receives one JSON line per routed request, its reply,
	// and each dropped notification: methods, ids, and accounts, never payloads.
	Trace io.Writer
}

type externalRoute struct {
	accountID string
	method    string
	message   protocol.Message
	excluded  map[string]struct{}
	section   *sectionMove
}

type serverRequestRoute struct {
	accountID string
	original  json.RawMessage
}

type Event struct {
	Type      string `json:"type"`
	AccountID string `json:"accountId,omitempty"`
	Message   string `json:"message,omitempty"`
	Data      any    `json:"data,omitempty"`
}

// Multiplexer presents one app-server connection to ChatGPT.app while owning
// one real app-server process per ChatGPT subscription.
type Multiplexer struct {
	realExecutable string
	realArgs       []string
	environment    []string
	store          *state.Store
	output         io.Writer
	trace          io.Writer
	traceMu        sync.Mutex

	childrenMu sync.RWMutex
	children   map[string]*backend.Child
	inbound    chan backend.Inbound

	initializationMu sync.RWMutex
	initializeParams json.RawMessage
	initialized      bool

	externalMu     sync.Mutex
	externalRoutes map[string]externalRoute
	sectionMu      sync.RWMutex
	sections       sectionView
	serverMu       sync.Mutex
	serverRoutes   map[string]serverRequestRoute
	serverSequence atomic.Uint64

	outputMu sync.Mutex
	eventsMu sync.RWMutex
	events   map[chan Event]struct{}

	profileMu     sync.Mutex
	modelsMu      sync.Mutex
	modelsCache   map[string]modelCatalog
	modelsVersion string
	profileClient *http.Client
	profileCache  map[string]profileCacheEntry
	now           func() time.Time

	resetCreditsMu       sync.Mutex
	resetCreditsCache    map[string]resetCreditsCacheEntry
	resetCreditsEndpoint string

	previewMu        sync.RWMutex
	rateLimitPreview *RateLimitPreview

	resetPreviewMu sync.RWMutex
	resetPreviews  map[string]ResetCreditsPreview

	mutedMu sync.Mutex
	muted   map[mutedNotification]struct{}

	snapshots *snapshotCache

	inboxMu sync.Mutex
	inboxes map[string]*net.UnixListener
}

func New(options Options) (*Multiplexer, error) {
	if options.RealExecutable == "" || options.Store == nil || options.Output == nil {
		return nil, errors.New("real executable, store, and output are required")
	}
	return &Multiplexer{
		realExecutable:       options.RealExecutable,
		realArgs:             append([]string(nil), options.RealArgs...),
		environment:          append([]string(nil), options.Environment...),
		store:                options.Store,
		output:               options.Output,
		trace:                options.Trace,
		children:             make(map[string]*backend.Child),
		inbound:              make(chan backend.Inbound, 1024),
		externalRoutes:       make(map[string]externalRoute),
		serverRoutes:         make(map[string]serverRequestRoute),
		events:               make(map[chan Event]struct{}),
		profileClient:        &http.Client{Timeout: 10 * time.Second},
		profileCache:         make(map[string]profileCacheEntry),
		modelsCache:          make(map[string]modelCatalog),
		now:                  time.Now,
		resetCreditsCache:    make(map[string]resetCreditsCacheEntry),
		resetCreditsEndpoint: rateLimitResetCreditsURL,
		resetPreviews:        make(map[string]ResetCreditsPreview),
		snapshots:            newSnapshotCache(),
		inboxes:              make(map[string]*net.UnixListener),
	}, nil
}

func (m *Multiplexer) Start(ctx context.Context) error {
	for _, account := range m.store.Accounts() {
		if _, err := m.startChild(ctx, account); err != nil {
			fmt.Fprintf(os.Stderr, "codex-mux: start account %s: %v\n", account.ID, err)
		}
	}
	if len(m.childEntries()) == 0 {
		return errors.New("no Codex app-server process could be started")
	}
	go m.inboundLoop(ctx)
	m.reopenInboxes()
	go m.syncManagedConfigLoop(ctx)
	go m.reconcileUnifiedCatalogLoop(ctx)
	return nil
}

func (m *Multiplexer) syncManagedConfigLoop(ctx context.Context) {
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if pruned, err := m.store.PruneAbandonedAccounts(m.now()); err != nil {
				fmt.Fprintf(os.Stderr, "codex-mux: prune abandoned accounts: %v\n", err)
			} else if len(pruned) > 0 {
				m.publish(Event{Type: "account-updated", Message: fmt.Sprintf("Removed %d unfinished sign-ins", len(pruned))})
			}
			if err := m.store.SyncManagedConfig(); err != nil {
				fmt.Fprintf(os.Stderr, "codex-mux: sync shared plugin config: %v\n", err)
			}
		}
	}
}

func (m *Multiplexer) Close() {
	m.closeInboxes()
	for _, entry := range m.childEntries() {
		_ = entry.child.Close()
	}
}

func (m *Multiplexer) HandleClient(message protocol.Message) {
	if message.Method == "" && len(message.ID) > 0 {
		m.handleServerRequestResponse(message)
		return
	}
	if message.Method == "initialize" && len(message.ID) > 0 {
		go m.initialize(message)
		return
	}
	if len(message.ID) == 0 {
		m.handleClientNotification(message)
		return
	}

	switch message.Method {
	case "thread/list":
		go m.aggregateThreadList(message)
	case "thread/start":
		go m.routeNewThread(message)
	case "account/rateLimits/read":
		go m.routeAggregatedRateLimits(message)
	case "experimentalFeature/enablement/set":
		go m.broadcastRequest(message)
	default:
		m.routeExistingRequest(message)
	}
}

func (m *Multiplexer) initialize(message protocol.Message) {
	m.initializationMu.Lock()
	m.initializeParams = append(json.RawMessage(nil), message.Params...)
	m.initializationMu.Unlock()

	var firstResult json.RawMessage
	var firstErr error
	for _, entry := range m.childEntries() {
		ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
		response, err := entry.child.Request(ctx, "initialize", message.Params)
		cancel()
		if err != nil {
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		if firstResult == nil {
			firstResult = response.Result
		}
	}
	if firstResult == nil {
		m.write(protocol.Failure(message.ID, -32000, fmt.Sprintf("failed to initialize account pool: %v", firstErr)))
		return
	}
	m.recordModelsVersion(firstResult)
	m.write(protocol.Success(message.ID, firstResult))
}

// broadcastRequest applies an account-agnostic setting to every child and
// answers with the controller's result. The desktop enables features such as
// thread history migrations at runtime, and each app-server keeps its own
// enablement, so a request delivered to one account would leave the others
// behind.
func (m *Multiplexer) broadcastRequest(message protocol.Message) {
	controllerID := ""
	if controller, ok := m.store.Controller(); ok {
		controllerID = controller.ID
	}
	var result json.RawMessage
	var firstErr error
	for _, entry := range m.childEntries() {
		ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
		response, err := entry.child.Request(ctx, message.Method, message.Params)
		cancel()
		if err != nil {
			if firstErr == nil {
				firstErr = err
			}
			continue
		}
		if result == nil || entry.account.ID == controllerID {
			result = response.Result
		}
	}
	if result == nil {
		m.write(protocol.Failure(message.ID, -32029, fmt.Sprintf("%s: %v", message.Method, firstErr)))
		return
	}
	m.write(protocol.Success(message.ID, result))
}

func (m *Multiplexer) handleClientNotification(message protocol.Message) {
	if message.Method == "initialized" {
		m.initializationMu.Lock()
		m.initialized = true
		m.initializationMu.Unlock()
		for _, entry := range m.childEntries() {
			_ = entry.child.Send(message)
		}
		return
	}
	if controller, ok := m.controllerChild(); ok {
		_ = controller.Send(message)
	}
}

func (m *Multiplexer) routeNewThread(message protocol.Message) {
	ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
	defer cancel()
	support := m.modelSupportFor(ctx, modelFromParams(message.Params))
	if support.native && len(support.supporting) == 0 {
		m.write(protocol.Failure(message.ID, -32030, support.message("")))
		return
	}
	account, reason, err := m.chooseAccountExcluding(ctx, support.unsupported)
	if preferred, ok := m.preferredAccount(ctx, support.unsupported); ok {
		account, reason, err = preferred, RouteReason{Preferred: true}, nil
	}
	if err != nil {
		if errors.Is(err, errNoSubscriptionCapacity) {
			if support.native {
				m.write(protocol.Failure(message.ID, -32030, support.message("")))
				return
			}
			m.write(m.allSubscriptionsDepleted(ctx, message.ID))
			return
		}
		m.write(protocol.Failure(message.ID, -32020, err.Error()))
		return
	}
	if err := m.forward(account.ID, message); err != nil {
		m.write(protocol.Failure(message.ID, -32021, err.Error()))
		return
	}
	m.publish(Event{
		Type:      "thread-routed",
		AccountID: account.ID,
		Message:   fmt.Sprintf("New chat pinned to %s", account.Label),
		Data:      reason,
	})
}

func (m *Multiplexer) routeExistingRequest(message protocol.Message) {
	accountID := ""
	if scopedAccountID, cleanedParams, ok := scopedPluginRequest(message.Method, message.Params); ok {
		if account, exists := m.store.Account(scopedAccountID); exists && account.Enabled {
			message.Params = cleanedParams
			if err := m.forward(scopedAccountID, message); err != nil {
				m.write(protocol.Failure(message.ID, -32023, err.Error()))
			}
			return
		}
	}
	threadID := threadIDFromParams(message.Params)
	if threadID != "" {
		accountID, _ = m.threadOwner(threadID)
	}
	var move *sectionMove
	if message.Method == "thread/section/move" {
		if parsed, ok := parseSectionMove(message.Params); ok {
			move = &parsed
			if home, ok := m.sectionHome(parsed.ThreadID); ok {
				accountID = home
			}
			message.Params = scopeBeforeThread(
				message.Params,
				parsed,
				m.store.SectionOrder(parsed.SectionID),
				func(id string) bool { return m.inSection(id, accountID, parsed.SectionID) },
			)
		}
	}
	if accountID == "" {
		if controller, ok := m.store.Controller(); ok {
			accountID = controller.ID
		}
	}
	if accountID == "" {
		m.write(protocol.Failure(message.ID, -32022, "no controller account is configured"))
		return
	}
	if threadID != "" && (message.Method == "turn/start" || message.Method == "thread/settings/update") {
		if refusal, ok := m.refuseUnsupportedModel(message, accountID); ok {
			m.write(refusal)
			return
		}
	}
	if message.Method == "turn/start" && threadID != "" {
		go m.routeTurnStart(message, threadID, accountID)
		return
	}
	if err := m.forwardRoute(externalRoute{accountID: accountID, method: message.Method, message: message, section: move}); err != nil {
		m.write(protocol.Failure(message.ID, -32023, err.Error()))
	}
}

func (m *Multiplexer) forward(accountID string, message protocol.Message) error {
	return m.forwardWithExclusions(accountID, message, nil)
}

func (m *Multiplexer) forwardWithExclusions(accountID string, message protocol.Message, excluded map[string]struct{}) error {
	return m.forwardRoute(externalRoute{
		accountID: accountID,
		method:    message.Method,
		message:   message,
		excluded:  cloneAccountSet(excluded),
	})
}

func (m *Multiplexer) forwardRoute(route externalRoute) error {
	accountID, message := route.accountID, route.message
	child, ok := m.child(accountID)
	if !ok {
		return fmt.Errorf("account %s is unavailable", accountID)
	}
	key := protocol.RequestIDKey(message.ID)
	m.traceEvent(traceRoute(message, key, accountID))
	m.externalMu.Lock()
	m.externalRoutes[key] = route
	m.externalMu.Unlock()
	if err := child.Send(message); err != nil {
		m.externalMu.Lock()
		delete(m.externalRoutes, key)
		m.externalMu.Unlock()
		return err
	}
	return nil
}

func (m *Multiplexer) routeAggregatedRateLimits(message protocol.Message) {
	ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
	defer cancel()
	rateLimits, err := m.AggregatedRateLimits(ctx)
	if err != nil {
		m.write(protocol.Failure(message.ID, -32024, err.Error()))
		return
	}
	result, err := json.Marshal(map[string]any{"rateLimits": rateLimits})
	if err != nil {
		m.write(protocol.Failure(message.ID, -32025, err.Error()))
		return
	}
	m.write(protocol.Success(message.ID, result))
}

// refuseUnsupportedModel answers a model request for a chat whose owning
// subscription cannot run that model. Codex 0.153 does not let a chat move
// between subscriptions safely, so the answer names where the model works.
func (m *Multiplexer) refuseUnsupportedModel(message protocol.Message, ownerID string) (protocol.Message, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
	defer cancel()
	support := m.modelSupportFor(ctx, modelFromParams(message.Params))
	if !support.native || support.supportsAccount(ownerID) {
		return protocol.Message{}, false
	}
	ownerLabel := ownerID
	if account, ok := m.store.Account(ownerID); ok {
		ownerLabel = account.Label
	}
	return protocol.Failure(message.ID, -32030, support.message(ownerLabel)), true
}

func (m *Multiplexer) routeTurnStart(message protocol.Message, threadID, ownerID string) {
	ctx, cancel := context.WithTimeout(context.Background(), 2*requestTimeout)
	defer cancel()
	snapshot, err := m.routingSnapshot(ctx, ownerID)
	if err != nil || accountHasCapacity(snapshot) {
		if err := m.forward(ownerID, message); err != nil {
			m.write(protocol.Failure(message.ID, -32023, err.Error()))
		}
		return
	}
	excluded := map[string]struct{}{ownerID: {}}
	m.failoverTurn(ctx, message, threadID, ownerID, excluded)
}

func (m *Multiplexer) failoverTurn(
	ctx context.Context,
	message protocol.Message,
	threadID string,
	sourceAccountID string,
	excluded map[string]struct{},
) {
	fallback, _, err := m.chooseAccountExcluding(ctx, excluded)
	if err != nil {
		m.write(m.allSubscriptionsDepleted(ctx, message.ID))
		return
	}
	if err := m.resumeThreadOnAccount(ctx, threadID, sourceAccountID, fallback.ID); err != nil {
		if errors.Is(err, errStillOpen) || errors.Is(err, errUnsettled) {
			m.write(m.chatCannotMove(ctx, message.ID, sourceAccountID, fallback.Label, err))
			return
		}
		m.write(protocol.Failure(message.ID, -32027, fmt.Sprintf("move chat to %s: %v", fallback.Label, err)))
		return
	}
	if err := m.store.SetThreadOwner(threadID, fallback.ID); err != nil {
		m.write(protocol.Failure(message.ID, -32028, err.Error()))
		return
	}
	m.releaseThread(ctx, sourceAccountID, threadID)
	if err := m.forwardWithExclusions(fallback.ID, message, excluded); err != nil {
		m.write(protocol.Failure(message.ID, -32023, err.Error()))
		return
	}
	m.publish(Event{
		Type:      "thread-failed-over",
		AccountID: fallback.ID,
		Message:   fmt.Sprintf("Chat continued with %s", fallback.Label),
		Data:      map[string]any{"threadId": threadID, "previousAccountId": sourceAccountID},
	})
}

var (
	errStillOpen = errors.New("the chat is still open on that subscription from an earlier move")
	errUnsettled = errors.New("the chat's history has not settled yet")
)

// threadLoadedOn reports whether an app-server holds a live session for the
// thread. Its in-memory history cursor cannot be refreshed, so such a session
// must not resume the chat again.
func threadLoadedOn(ctx context.Context, child *backend.Child, threadID string) bool {
	response, err := child.Request(ctx, "thread/loaded/list", json.RawMessage(`{}`))
	if err != nil {
		return true
	}
	var decoded struct {
		Data []string `json:"data"`
	}
	if json.Unmarshal(response.Result, &decoded) != nil {
		return true
	}
	return slices.Contains(decoded.Data, threadID)
}

func (m *Multiplexer) resumeThreadOnAccount(ctx context.Context, threadID, sourceAccountID, targetAccountID string) error {
	source, ok := m.child(sourceAccountID)
	if !ok {
		return fmt.Errorf("source subscription is unavailable")
	}
	target, ok := m.child(targetAccountID)
	if !ok {
		return fmt.Errorf("target subscription is unavailable")
	}
	readParams, _ := json.Marshal(map[string]any{"threadId": threadID, "includeTurns": false})
	readResponse, err := source.Request(ctx, "thread/read", readParams)
	if err != nil {
		return fmt.Errorf("read existing chat: %w", err)
	}
	var readResult struct {
		Thread struct {
			ID            string `json:"id"`
			Path          string `json:"path"`
			CWD           string `json:"cwd"`
			ModelProvider string `json:"modelProvider"`
		} `json:"thread"`
	}
	if err := json.Unmarshal(readResponse.Result, &readResult); err != nil {
		return fmt.Errorf("decode existing chat: %w", err)
	}
	if readResult.Thread.ID == "" || readResult.Thread.Path == "" {
		return errors.New("existing chat has no resumable history path")
	}
	resume := map[string]any{
		"threadId":      threadID,
		"history":       nil,
		"cwd":           readResult.Thread.CWD,
		"model":         nil,
		"modelProvider": readResult.Thread.ModelProvider,
		// The desktop loads the turns itself; hydrating a long chat here ran the
		// move past its 60-second limit.
		"excludeTurns": true,
	}
	sourceAccount, ok := m.store.Account(sourceAccountID)
	if !ok {
		return fmt.Errorf("source subscription is unavailable")
	}
	targetAccount, ok := m.store.Account(targetAccountID)
	if !ok {
		return fmt.Errorf("target subscription is unavailable")
	}
	// Codex 0.153 numbers rollout records per session and projects them per
	// account, under one stream per rollout file. The target gets exactly
	// what a native home would hold: the chat's row, every rollout file, and
	// every projection stream, taken from the owner's caught-up copy, and
	// then resumes by id. A session the target still holds from an earlier
	// move cannot be reused: its numbering cursor is stale and would corrupt
	// the shared rollout for both accounts.
	if threadLoadedOn(ctx, target, threadID) {
		return errStillOpen
	}
	// Reading the chat may make the source append a record; its projection
	// follows within moments.
	covered := false
	for attempt := 0; attempt < 10 && !covered; attempt++ {
		if attempt > 0 {
			time.Sleep(300 * time.Millisecond)
		}
		var err error
		if covered, err = projectionCoversRollout(sourceAccount.CodexHome, threadID); err != nil {
			return fmt.Errorf("check chat history: %w", err)
		}
	}
	if !covered {
		return errUnsettled
	}
	if err := syncThreadCopy(sourceAccount.CodexHome, targetAccount.CodexHome, threadID); err != nil {
		return fmt.Errorf("share chat history: %w", err)
	}
	resumeParams, _ := json.Marshal(resume)
	if _, err := target.Request(ctx, "thread/resume", resumeParams); err != nil {
		return fmt.Errorf("resume existing chat: %w", err)
	}
	// A quick move back must lift the previous release's notification mute.
	m.unmuteNotifications(targetAccountID, threadID)
	return nil
}

func (m *Multiplexer) handleServerRequestResponse(message protocol.Message) {
	key := protocol.RequestIDKey(message.ID)
	m.serverMu.Lock()
	route, ok := m.serverRoutes[key]
	if ok {
		delete(m.serverRoutes, key)
	}
	m.serverMu.Unlock()
	if !ok {
		return
	}
	message.ID = route.original
	if child, exists := m.child(route.accountID); exists {
		_ = child.Send(message)
	}
}

func (m *Multiplexer) inboundLoop(ctx context.Context) {
	for {
		select {
		case <-ctx.Done():
			return
		case inbound := <-m.inbound:
			m.handleInbound(inbound)
		}
	}
}

func (m *Multiplexer) handleInbound(inbound backend.Inbound) {
	message := inbound.Message
	if message.Method == "" && len(message.ID) > 0 {
		key := protocol.RequestIDKey(message.ID)
		m.externalMu.Lock()
		route, ok := m.externalRoutes[key]
		if ok {
			delete(m.externalRoutes, key)
		}
		m.externalMu.Unlock()
		if ok {
			reply := map[string]any{"reply": route.method, "id": key, "account": inbound.AccountID}
			if message.Error != nil {
				reply["error"] = message.Error.Message
			}
			m.traceEvent(reply)
			if route.method == "turn/start" && isUsageLimitResponse(message) {
				m.snapshots.forget(inbound.AccountID)
				go m.retryTurnAfterUsageLimit(route, inbound.AccountID)
				return
			}
			m.learnThreadOwner(route, inbound.AccountID, message.Result)
			m.learnSectionMove(route, message)
			if patched, ok := m.applySectionView(route, inbound.AccountID, message); ok {
				m.write(patched)
				return
			}
			m.writeRaw(inbound.Raw)
		}
		return
	}
	if message.Method != "" && len(message.ID) > 0 {
		m.forwardServerRequest(inbound)
		return
	}
	if message.Method == "account/rateLimits/updated" {
		m.rememberRateLimitUpdate(inbound.AccountID, message.Params)
		go m.forwardAggregatedRateLimitNotification(inbound.Raw)
		return
	}
	if message.Method == "account/login/completed" || message.Method == "account/updated" {
		m.snapshots.forget(inbound.AccountID)
	}
	if message.Method == "thread/started" {
		if threadID := threadIDFromNotification(message.Params); threadID != "" {
			_ = m.store.SetThreadOwner(threadID, inbound.AccountID)
		}
	}
	if message.Method == "turn/completed" ||
		message.Method == "account/login/completed" ||
		message.Method == "account/updated" {
		go m.publishAccountRefresh(inbound.AccountID)
	}
	if m.mutedNotification(inbound.AccountID, message.Params) {
		return
	}
	if m.shouldForwardNotification(inbound.AccountID, message) {
		m.writeRaw(inbound.Raw)
		return
	}
	m.traceEvent(map[string]any{"dropped": message.Method, "account": inbound.AccountID})
}

// traceRoute names a routed request; for an MCP call it adds the server,
// tool, or resource it targets, never the arguments.
func traceRoute(message protocol.Message, key, accountID string) map[string]any {
	fields := map[string]any{"routed": message.Method, "id": key, "account": accountID, "thread": threadIDFromParams(message.Params)}
	if strings.HasPrefix(message.Method, "mcpServer/") {
		var target struct {
			Server string `json:"server"`
			Tool   string `json:"tool"`
			URI    string `json:"uri"`
		}
		if json.Unmarshal(message.Params, &target) == nil {
			fields["server"], fields["tool"], fields["uri"] = target.Server, target.Tool, target.URI
		}
	}
	return fields
}

func (m *Multiplexer) traceEvent(fields map[string]any) {
	if m.trace == nil {
		return
	}
	fields["at"] = time.Now().Format(time.RFC3339Nano)
	line, err := json.Marshal(fields)
	if err != nil {
		return
	}
	m.traceMu.Lock()
	defer m.traceMu.Unlock()
	_, _ = m.trace.Write(append(line, '\n'))
}

func (m *Multiplexer) rememberRateLimitUpdate(accountID string, params json.RawMessage) {
	var update struct {
		RateLimits *RateLimits `json:"rateLimits"`
	}
	if json.Unmarshal(params, &update) != nil || update.RateLimits == nil {
		return
	}
	m.snapshots.updateRateLimits(accountID, *update.RateLimits, m.now())
}

func (m *Multiplexer) forwardAggregatedRateLimitNotification(fallback []byte) {
	ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
	defer cancel()
	rateLimits, err := m.AggregatedRateLimits(ctx)
	if err != nil {
		m.writeRaw(fallback)
		return
	}
	params, err := json.Marshal(map[string]any{"rateLimits": rateLimits})
	if err != nil {
		m.writeRaw(fallback)
		return
	}
	m.write(protocol.Message{Method: "account/rateLimits/updated", Params: params})
}

func (m *Multiplexer) retryTurnAfterUsageLimit(route externalRoute, exhaustedAccountID string) {
	threadID := threadIDFromParams(route.message.Params)
	if threadID == "" {
		ctx, cancel := context.WithTimeout(context.Background(), requestTimeout)
		defer cancel()
		m.write(m.allSubscriptionsDepleted(ctx, route.message.ID))
		return
	}
	excluded := cloneAccountSet(route.excluded)
	if excluded == nil {
		excluded = make(map[string]struct{})
	}
	excluded[exhaustedAccountID] = struct{}{}
	ctx, cancel := context.WithTimeout(context.Background(), 2*requestTimeout)
	defer cancel()
	m.failoverTurn(ctx, route.message, threadID, exhaustedAccountID, excluded)
}

func (m *Multiplexer) forwardServerRequest(inbound backend.Inbound) {
	sequence := m.serverSequence.Add(1)
	newID := protocol.StringID(fmt.Sprintf("codex-mux:%s:%d", inbound.AccountID, sequence))
	key := protocol.RequestIDKey(newID)
	m.serverMu.Lock()
	m.serverRoutes[key] = serverRequestRoute{
		accountID: inbound.AccountID,
		original:  append(json.RawMessage(nil), inbound.Message.ID...),
	}
	m.serverMu.Unlock()
	inbound.Message.ID = newID
	m.write(inbound.Message)
}

// requestScopedNotifications only follow a request the desktop sent that
// account: a command or process it runs, an MCP event stream it opened, or a
// file search it started.
var requestScopedNotifications = []string{
	"command/exec/",
	"process/",
	"mcpServer/event/stream/",
	"fuzzyFileSearch/",
}

// shouldForwardNotification passes on everything the controller says, and
// from the other accounts whatever concerns one of their chats or answers a
// request routed to them. Their account-wide notifications (skills, apps,
// remote control) would repeat the controller's.
func (m *Multiplexer) shouldForwardNotification(accountID string, message protocol.Message) bool {
	controller, ok := m.store.Controller()
	if ok && controller.ID == accountID {
		return true
	}
	for _, prefix := range []string{"thread/", "turn/", "item/", "hook/", "rawResponse"} {
		if strings.HasPrefix(message.Method, prefix) {
			return true
		}
	}
	if threadIDFromParams(message.Params) != "" {
		return true
	}
	for _, prefix := range requestScopedNotifications {
		if strings.HasPrefix(message.Method, prefix) {
			return true
		}
	}
	return false
}

func (m *Multiplexer) learnThreadOwner(route externalRoute, accountID string, result json.RawMessage) {
	switch route.method {
	case "thread/start", "thread/fork", "thread/resume", "thread/unarchive":
		if threadID := threadIDFromResult(result); threadID != "" {
			_ = m.store.SetThreadOwner(threadID, accountID)
		}
	}
}

// learnSectionMove records a pin or reorder the account accepted in the one
// order the sidebar shows.
func (m *Multiplexer) learnSectionMove(route externalRoute, message protocol.Message) {
	if route.section == nil || message.Error != nil {
		return
	}
	move := *route.section
	m.sectionMu.Lock()
	m.sections.record(route.accountID, move)
	m.sectionMu.Unlock()
	if move.SectionID == "" {
		_ = m.store.RemoveFromSections(move.ThreadID)
		return
	}
	_ = m.store.MoveInSection(move.SectionID, move.ThreadID, move.BeforeThreadID)
}

func (m *Multiplexer) write(message protocol.Message) {
	encoded, err := protocol.Encode(message)
	if err != nil {
		fmt.Fprintf(os.Stderr, "codex-mux: encode response: %v\n", err)
		return
	}
	m.writeRaw(encoded)
}

func (m *Multiplexer) writeRaw(encoded []byte) {
	m.outputMu.Lock()
	defer m.outputMu.Unlock()
	_, _ = m.output.Write(append(encoded, '\n'))
}

type childEntry struct {
	account state.Account
	child   *backend.Child
}

func (m *Multiplexer) childEntries() []childEntry {
	accounts := m.store.Accounts()
	m.childrenMu.RLock()
	defer m.childrenMu.RUnlock()
	entries := make([]childEntry, 0, len(accounts))
	for _, account := range accounts {
		if child := m.children[account.ID]; child != nil {
			entries = append(entries, childEntry{account: account, child: child})
		}
	}
	return entries
}

func (m *Multiplexer) rememberListings(view sectionView) {
	m.sectionMu.Lock()
	defer m.sectionMu.Unlock()
	m.sections.merge(view)
}

func (m *Multiplexer) inSection(threadID, accountID, sectionID string) bool {
	m.sectionMu.RLock()
	defer m.sectionMu.RUnlock()
	return m.sections.inSection(threadID, accountID, sectionID)
}

func (m *Multiplexer) sectionHome(threadID string) (string, bool) {
	m.sectionMu.RLock()
	defer m.sectionMu.RUnlock()
	return m.sections.home(threadID)
}

// sectionFields returns the section of the copy the sidebar shows when it is
// held by an account other than the one answering.
func (m *Multiplexer) sectionFields(threadID, answeringAccountID string) (map[string]any, bool) {
	m.sectionMu.RLock()
	defer m.sectionMu.RUnlock()
	home, ok := m.sections.home(threadID)
	if !ok || home == answeringAccountID {
		return nil, false
	}
	return m.sections.copies[threadID][home], true
}

// threadOwner is the subscription a chat belongs to: the recorded one or, for
// a chat the router never saw start, the first account whose home holds its
// rollout, which is recorded from then on.
func (m *Multiplexer) threadOwner(threadID string) (string, bool) {
	if owner, ok := m.store.ThreadOwner(threadID); ok {
		return owner, true
	}
	for _, account := range m.store.Accounts() {
		if len(threadRollouts(account.CodexHome, threadID)) == 0 {
			continue
		}
		if err := m.store.SetThreadOwner(threadID, account.ID); err != nil {
			return "", false
		}
		return account.ID, true
	}
	return "", false
}

func (m *Multiplexer) child(accountID string) (*backend.Child, bool) {
	m.childrenMu.RLock()
	defer m.childrenMu.RUnlock()
	child, ok := m.children[accountID]
	return child, ok
}

func (m *Multiplexer) controllerChild() (*backend.Child, bool) {
	controller, ok := m.store.Controller()
	if !ok {
		return nil, false
	}
	return m.child(controller.ID)
}

func (m *Multiplexer) startChild(ctx context.Context, account state.Account) (*backend.Child, error) {
	if child, ok := m.child(account.ID); ok {
		return child, nil
	}
	child, err := backend.Start(
		account.ID,
		account.CodexHome,
		m.realExecutable,
		m.realArgs,
		m.environment,
		m.inbound,
	)
	if err != nil {
		return nil, err
	}
	m.childrenMu.Lock()
	m.children[account.ID] = child
	m.childrenMu.Unlock()

	m.initializationMu.RLock()
	params := append(json.RawMessage(nil), m.initializeParams...)
	initialized := m.initialized
	m.initializationMu.RUnlock()
	if len(params) > 0 {
		requestCtx, cancel := context.WithTimeout(ctx, requestTimeout)
		_, err := child.Request(requestCtx, "initialize", params)
		cancel()
		if err != nil {
			return nil, err
		}
		if initialized {
			_ = child.Send(protocol.Message{Method: "initialized"})
		}
	}
	return child, nil
}

func (m *Multiplexer) SubscribeEvents() (<-chan Event, func()) {
	channel := make(chan Event, 32)
	m.eventsMu.Lock()
	m.events[channel] = struct{}{}
	m.eventsMu.Unlock()
	return channel, func() {
		m.eventsMu.Lock()
		if _, ok := m.events[channel]; ok {
			delete(m.events, channel)
			close(channel)
		}
		m.eventsMu.Unlock()
	}
}

func (m *Multiplexer) publish(event Event) {
	m.eventsMu.RLock()
	defer m.eventsMu.RUnlock()
	for channel := range m.events {
		select {
		case channel <- event:
		default:
		}
	}
}

func (m *Multiplexer) publishAccountRefresh(accountID string) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	snapshot, err := m.accountSnapshot(ctx, accountID)
	if err == nil {
		m.publish(Event{Type: "account-updated", AccountID: accountID, Data: snapshot})
	}
}

func threadIDFromParams(params json.RawMessage) string {
	if len(params) == 0 {
		return ""
	}
	var decoded map[string]any
	if json.Unmarshal(params, &decoded) != nil {
		return ""
	}
	for _, key := range []string{"threadId", "thread_id"} {
		if value, ok := decoded[key].(string); ok {
			return value
		}
	}
	return ""
}

func threadIDFromResult(result json.RawMessage) string {
	var decoded struct {
		Thread struct {
			ID string `json:"id"`
		} `json:"thread"`
	}
	if json.Unmarshal(result, &decoded) != nil {
		return ""
	}
	return decoded.Thread.ID
}

func threadIDFromNotification(params json.RawMessage) string {
	return threadIDFromResult(params)
}

func accountHasCapacity(snapshot AccountSnapshot) bool {
	if !snapshot.Enabled || !snapshot.Connected || snapshot.AuthType != "chatgpt" {
		return false
	}
	return windowCapacity(snapshot.RateLimits) || creditsAvailable(snapshot.RateLimits)
}

func isUsageLimitResponse(message protocol.Message) bool {
	if message.Error == nil {
		return false
	}
	text := strings.ToLower(message.Error.Message + " " + string(message.Error.Data))
	return strings.Contains(text, "usage_limit") ||
		strings.Contains(text, "usage limit") ||
		strings.Contains(text, "rate_limit") ||
		strings.Contains(text, "rate limit") ||
		strings.Contains(text, "quota")
}

func (m *Multiplexer) allSubscriptionsDepleted(ctx context.Context, id json.RawMessage) protocol.Message {
	var resetsAt *int64
	if preview := m.currentRateLimitPreview(); preview != nil && preview.Mode.isAllDepleted() {
		resetsAt = preview.ResetsAt
	} else if limits, err := m.AggregatedRateLimits(ctx); err == nil {
		weekly, _ := longestAndShortestWindow(limits)
		if weekly != nil {
			resetsAt = weekly.ResetsAt
		}
	}
	return allSubscriptionsDepleted(id, resetsAt)
}

// chatCannotMove explains why a turn stays on a depleted account when the chat
// cannot be handed to the other subscription safely right now.
func (m *Multiplexer) chatCannotMove(ctx context.Context, id json.RawMessage, accountID, fallbackLabel string, cause error) protocol.Message {
	label := accountID
	if account, ok := m.store.Account(accountID); ok {
		label = account.Label
	}
	depleted := fmt.Sprintf("%s is out of usage", label)
	if snapshot, err := m.routingSnapshot(ctx, accountID); err == nil {
		if weekly, _ := longestAndShortestWindow(snapshot.RateLimits); weekly != nil && weekly.ResetsAt != nil {
			depleted = fmt.Sprintf(
				"%s is out of usage until %s",
				label,
				time.Unix(*weekly.ResetsAt, 0).In(time.Local).Format("Monday, 2 January at 3:04 PM"),
			)
		}
	}
	reason := fmt.Sprintf(
		"this chat is still open on %s from an earlier move, so it can move back only after the app restarts",
		fallbackLabel,
	)
	if errors.Is(cause, errUnsettled) {
		reason = "this chat's history is still being written, so it cannot move yet; try again in a moment"
	}
	return protocol.Failure(id, -32026, fmt.Sprintf("%s and %s. Start a new chat to continue on %s now.", depleted, reason, fallbackLabel))
}

func allSubscriptionsDepleted(id json.RawMessage, resetsAt *int64) protocol.Message {
	message := "All connected subscriptions are depleted. Add another subscription or wait for usage to reset."
	if resetsAt != nil {
		reset := time.Unix(*resetsAt, 0).In(time.Local)
		message = fmt.Sprintf(
			"All connected subscriptions are depleted. Usage resets on %s.",
			reset.Format("Monday, 2 January at 3:04 PM"),
		)
	}
	return protocol.Failure(
		id,
		-32026,
		message,
	)
}

func cloneAccountSet(source map[string]struct{}) map[string]struct{} {
	if len(source) == 0 {
		return nil
	}
	clone := make(map[string]struct{}, len(source))
	for accountID := range source {
		clone[accountID] = struct{}{}
	}
	return clone
}

func sortThreads(threads []map[string]any) {
	sort.SliceStable(threads, func(i, j int) bool {
		return numericField(threads[i], "updatedAt", "createdAt") > numericField(threads[j], "updatedAt", "createdAt")
	})
}

func numericField(value map[string]any, keys ...string) float64 {
	for _, key := range keys {
		if number, ok := value[key].(float64); ok {
			return number
		}
	}
	return 0
}
