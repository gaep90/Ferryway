// Package ops dispatches the operations the central sends on the channel.
//
// Rules (specification "operazioni fisse"; stage 4 design): a closed list of
// types with typed parameters checked here; an operation id is executed at most
// once (the last 1000 accepted ids are kept in memory: fast reads do not use the
// on-disk journal); an operation past its deadline is refused; names must belong
// to the live inventory. Fast reads (inventory, definition.read) run in parallel
// with anything else, at most MaxFastReads at a time; one more is answered BUSY.
package ops

import (
	"context"
	"errors"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"ferryway/agent/internal/definition"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Operation types.
const (
	TypeInventory      = "inventory"
	TypeDefinitionRead = "definition.read"
	TypeBackup         = "backup" // long, journaled: handled by Dispatcher.Backup
	// TypeMigrationCopy is the phase 2 copy without stop or start, run by the backup executor.
	TypeMigrationCopy = "migration.copy"
)

// Defaults of the design.
const (
	DefaultMaxFastReads  = 2
	DefaultRememberedIDs = 1000
	InventoryMaxRuntime  = 60 * time.Second
	DefinitionMaxRuntime = 120 * time.Second
	maxOperationIDLen    = 128
	maxDetailLen         = 200
)

// stackKeyPattern accepts the keys the inventory produces: Compose project
// names (lower-case letters, digits, "-" and "_") and container names
// ([a-zA-Z0-9][a-zA-Z0-9_.-]*).
var stackKeyPattern = regexp.MustCompile(`^(compose|container):[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$`)

// Sender sends one frame; safe for concurrent use.
type Sender = func(*agentv1.Frame) error

// Collector produces the inventory (inventory.Collector).
type Collector interface {
	Collect(ctx context.Context) (*inventory.Result, error)
}

// LongOps runs long operations with their own slot, deadline and result rules
// (stage 10: the restore.* types, restore.Executor).
type LongOps interface {
	Handles(opType string) bool
	Handle(ctx context.Context, op *agentv1.Operation, send Sender)
	Cancel(id string)
	ResyncEntries(send Sender) []*agentv1.JournalEntry
	Running() string
}

// DefinitionReader reads definitions (definition.Reader).
type DefinitionReader interface {
	Resolve(ctx context.Context, key string) (*inventory.Scan, *inventory.Stack, error)
	Read(ctx context.Context, operationID string, scan *inventory.Scan, st *inventory.Stack, readFiles bool) (*agentv1.DefinitionResult, error)
}

// LongOperation runs the long, journaled operations (backup.Executor): one at a
// time per node, each id at most once, detached from the connection.
type LongOperation interface {
	// Handle admits the operation (Accepted or Rejected is sent before it
	// returns) and runs it on a goroutine of its own.
	Handle(op *agentv1.Operation, send Sender)
	// Cancel asks the running operation to stop; false when id is not running.
	Cancel(id string) bool
}

// Dispatcher runs operations. One per agent: it keeps the accepted ids across
// connections.
type Dispatcher struct {
	Inventory   Collector
	Definitions DefinitionReader
	Restore     LongOps // nil: restore.* types are unknown
	Log         *slog.Logger
	Now         func() time.Time
	// MaxFastReads is the number of fast reads running at once (2).
	MaxFastReads int
	// ChunkBytes is the Inventory chunk size limit (inventory.MaxChunkBytes).
	ChunkBytes int
	// Backup runs "backup" operations; nil answers UNKNOWN_TYPE.
	Backup LongOperation

	mu       sync.Mutex
	fast     int
	accepted map[string]bool // accepted or reserved ids
	order    []string        // accepted ids, oldest first (bounded)
	running  map[string]context.CancelFunc
}

func (d *Dispatcher) now() time.Time {
	if d.Now != nil {
		return d.Now()
	}
	return time.Now()
}

func (d *Dispatcher) init() {
	if d.accepted == nil {
		d.accepted = map[string]bool{}
		d.running = map[string]context.CancelFunc{}
	}
}

func (d *Dispatcher) maxFast() int {
	if d.MaxFastReads > 0 {
		return d.MaxFastReads
	}
	return DefaultMaxFastReads
}

// Cancel cancels a running operation; unknown ids are ignored.
func (d *Dispatcher) Cancel(id string) {
	if d.Backup != nil && d.Backup.Cancel(id) {
		return
	}
	if d.Restore != nil {
		d.Restore.Cancel(id)
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	d.init()
	if c, ok := d.running[id]; ok {
		c()
	}
}

// longAcks is implemented by the restore executor (stage 10): result and log
// acknowledgements and the connection's sender for its numbered logs.
type longAcks interface {
	AckResult(id string)
	AckLogs(id string, seq uint64)
	Connected(send Sender, logAcks map[string]uint64)
	Disconnected()
}

// AckResult forwards a BackupResultAck (the central stored the result) to the restore
// and stack operations; the backup executor gets it from the channel directly.
func (d *Dispatcher) AckResult(id string) {
	if a, ok := d.Restore.(longAcks); ok {
		a.AckResult(id)
	}
}

// AckLogs forwards a LogAck to the restore and stack operations.
func (d *Dispatcher) AckLogs(id string, seq uint64) {
	if a, ok := d.Restore.(longAcks); ok {
		a.AckLogs(id, seq)
	}
}

// Connected gives the restore and stack operations the new connection (after Resync).
func (d *Dispatcher) Connected(send Sender, logAcks map[string]uint64) {
	if a, ok := d.Restore.(longAcks); ok {
		a.Connected(send, logAcks)
	}
}

// Disconnected is called when the connection ends.
func (d *Dispatcher) Disconnected() {
	if a, ok := d.Restore.(longAcks); ok {
		a.Disconnected()
	}
}

// typed is implemented by the restore executor: the types it runs, phase 2 ones included.
type typed interface{ Types() []string }

// OperationTypes lists every operation type this agent runs (Hello.operation_types, phase 2
// P3): only what is wired, so a node is never announced as able to run a type it lacks.
func (d *Dispatcher) OperationTypes() []string {
	out := []string{TypeInventory, TypeDefinitionRead}
	if d.Backup != nil {
		out = append(out, TypeBackup, TypeMigrationCopy)
	}
	if t, ok := d.Restore.(typed); ok {
		out = append(out, t.Types()...)
	}
	slices.Sort(out)
	return slices.Compact(out)
}

// CurrentOperation returns the running long operation for the heartbeat, "" if none.
func (d *Dispatcher) CurrentOperation() string {
	if d.Restore == nil {
		return ""
	}
	return d.Restore.Running()
}

// ResyncEntries returns the journal entries of the long operations for Resync.
func (d *Dispatcher) ResyncEntries(send Sender) []*agentv1.JournalEntry {
	if d.Restore == nil {
		return nil
	}
	return d.Restore.ResyncEntries(send)
}

// Handle processes one Operation frame until its result is sent. ctx ends with
// the connection. Call it on its own goroutine.
func (d *Dispatcher) Handle(ctx context.Context, op *agentv1.Operation, send Sender) {
	id := op.GetOperationId()
	reject := func(reason agentv1.RejectReason, detail string) {
		d.Log.Warn("operation rejected", "operation_id", id, "type", op.GetType(), "reason", reason.String())
		_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationRejected{OperationRejected: &agentv1.OperationRejected{
			OperationId: id, Reason: reason, Detail: detail,
		}}})
	}
	if id == "" || len(id) > maxOperationIDLen {
		reject(agentv1.RejectReason_REJECT_REASON_INVALID, "invalid operation id")
		return
	}
	if (op.GetType() == TypeBackup || op.GetType() == TypeMigrationCopy) && d.Backup != nil {
		// The delivery deadline is only an admission check for a long operation.
		d.Backup.Handle(op, send)
		return
	}
	if d.Restore != nil && d.Restore.Handles(op.GetType()) {
		d.Restore.Handle(ctx, op, send)
		return
	}
	var maxRuntime time.Duration
	switch op.GetType() {
	case TypeInventory:
		maxRuntime = InventoryMaxRuntime
		if op.GetInventory() == nil {
			reject(agentv1.RejectReason_REJECT_REASON_INVALID, "inventory parameters missing")
			return
		}
	case TypeDefinitionRead:
		maxRuntime = DefinitionMaxRuntime
		p := op.GetReadDefinition()
		if p == nil {
			reject(agentv1.RejectReason_REJECT_REASON_INVALID, "definition.read parameters missing")
			return
		}
		if !stackKeyPattern.MatchString(p.GetStackKey()) {
			reject(agentv1.RejectReason_REJECT_REASON_INVALID, "invalid stack key")
			return
		}
	default:
		reject(agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE, "operation type not supported by this agent version")
		return
	}
	if op.GetDeadlineUnixMs() <= 0 {
		reject(agentv1.RejectReason_REJECT_REASON_INVALID, "deadline missing")
		return
	}
	deadline := time.UnixMilli(op.GetDeadlineUnixMs())
	now := d.now()
	if !deadline.After(now) {
		reject(agentv1.RejectReason_REJECT_REASON_EXPIRED, "deadline already passed")
		return
	}
	if limit := now.Add(maxRuntime); deadline.After(limit) {
		deadline = limit
	}

	opCtx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	if reason, detail, ok := d.admit(id, cancel); !ok {
		reject(reason, detail)
		return
	}
	released := false
	release := func(keepID bool) {
		if released {
			return
		}
		released = true
		d.finish(id, keepID)
	}
	defer release(true)

	start := d.now()
	switch op.GetType() {
	case TypeInventory:
		d.accept(id, send)
		d.runInventory(opCtx, ctx, id, send, start)
	case TypeDefinitionRead:
		p := op.GetReadDefinition()
		scan, st, err := d.Definitions.Resolve(opCtx, p.GetStackKey())
		if errors.Is(err, definition.ErrUnknownStack) {
			release(false) // never executed: the id may be sent again
			reject(agentv1.RejectReason_REJECT_REASON_INVALID, "stack not in the inventory")
			return
		}
		d.accept(id, send)
		if err != nil {
			d.result(opCtx, ctx, id, send, start, nil, err)
			return
		}
		res, err := d.Definitions.Read(opCtx, id, scan, st, p.GetReadComposeFiles())
		var tr *agentv1.OperationResult
		if err == nil {
			tr = &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_Definition{Definition: res}}
		}
		d.result(opCtx, ctx, id, send, start, tr, err)
	}
}

// admit reserves the id and a fast-read slot.
func (d *Dispatcher) admit(id string, cancel context.CancelFunc) (agentv1.RejectReason, string, bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.init()
	if d.accepted[id] {
		return agentv1.RejectReason_REJECT_REASON_DUPLICATE, "operation id already executed", false
	}
	if d.fast >= d.maxFast() {
		return agentv1.RejectReason_REJECT_REASON_BUSY, "fast reads already running", false
	}
	d.fast++
	d.accepted[id] = true
	d.running[id] = cancel
	return 0, "", true
}

// finish frees the slot; keepID records the id as executed.
func (d *Dispatcher) finish(id string, keepID bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.fast--
	delete(d.running, id)
	if !keepID {
		delete(d.accepted, id)
		return
	}
	d.order = append(d.order, id)
	if len(d.order) > DefaultRememberedIDs {
		delete(d.accepted, d.order[0])
		d.order = d.order[1:]
	}
}

func (d *Dispatcher) accept(id string, send Sender) {
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationAccepted{OperationAccepted: &agentv1.OperationAccepted{OperationId: id}}})
}

func (d *Dispatcher) runInventory(opCtx, connCtx context.Context, id string, send Sender, start time.Time) {
	res, err := d.Inventory.Collect(opCtx)
	var tr *agentv1.OperationResult
	if err == nil {
		inventoryID := inventory.NewID()
		var chunks []*agentv1.Inventory
		chunks, err = inventory.Chunks(res, inventoryID, id, d.ChunkBytes)
		for i := 0; err == nil && i < len(chunks); i++ {
			if err = opCtx.Err(); err == nil {
				err = send(&agentv1.Frame{Body: &agentv1.Frame_Inventory{Inventory: chunks[i]}})
			}
		}
		if err == nil {
			tr = &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_Inventory{Inventory: &agentv1.InventoryResult{
				InventoryId: inventoryID, ChunkCount: uint32(len(chunks)),
			}}}
		}
	}
	d.result(opCtx, connCtx, id, send, start, tr, err)
}

// result sends the OperationResult. tr carries the typed result on success.
func (d *Dispatcher) result(opCtx, connCtx context.Context, id string, send Sender, start time.Time, tr *agentv1.OperationResult, err error) {
	if connCtx.Err() != nil {
		d.Log.Warn("operation abandoned: connection closed", "operation_id", id)
		return
	}
	r := tr
	if r == nil {
		r = &agentv1.OperationResult{}
	}
	r.OperationId = id
	switch {
	case err == nil:
		r.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
	case errors.Is(opCtx.Err(), context.DeadlineExceeded):
		r.Outcome, r.Detail, r.TypedResult = agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT, "deadline reached", nil
	case errors.Is(opCtx.Err(), context.Canceled):
		r.Outcome, r.Detail, r.TypedResult = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED, "cancelled", nil
	default:
		r.Outcome, r.Detail, r.TypedResult = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, Detail(err), nil
	}
	d.Log.Info("operation finished", "operation_id", id, "outcome", r.Outcome.String(),
		"duration_ms", d.now().Sub(start).Milliseconds())
	if err := send(&agentv1.Frame{Body: &agentv1.Frame_OperationResult{OperationResult: r}}); err != nil {
		d.Log.Warn("could not send the operation result", "operation_id", id, "error", err.Error())
	}
}

// Detail is the safe, bounded text of an operation error: the first line of
// the error. Errors here come from the Docker client (object names, HTTP status)
// or are fixed codes; file content and Compose output never reach them.
func Detail(err error) string {
	var tl *definition.TooLargeError
	if errors.As(err, &tl) {
		return tl.Error()
	}
	s := err.Error()
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		s = s[:i]
	}
	if len(s) > maxDetailLen {
		s = s[:maxDetailLen] + "..."
	}
	return s
}

// PushInventory sends an unsolicited inventory (empty operation_id) when a
// fast-read slot is free; otherwise it skips this round.
func (d *Dispatcher) PushInventory(ctx context.Context, send Sender) {
	d.mu.Lock()
	d.init()
	if d.fast >= d.maxFast() {
		d.mu.Unlock()
		d.Log.Debug("unsolicited inventory skipped: fast reads busy")
		return
	}
	d.fast++
	d.mu.Unlock()
	defer func() {
		d.mu.Lock()
		d.fast--
		d.mu.Unlock()
	}()
	ctx, cancel := context.WithTimeout(ctx, InventoryMaxRuntime)
	defer cancel()
	res, err := d.Inventory.Collect(ctx)
	if err == nil {
		var chunks []*agentv1.Inventory
		if chunks, err = inventory.Chunks(res, inventory.NewID(), "", d.ChunkBytes); err == nil {
			for _, c := range chunks {
				if err = send(&agentv1.Frame{Body: &agentv1.Frame_Inventory{Inventory: c}}); err != nil {
					break
				}
			}
		}
	}
	if err != nil && ctx.Err() == nil {
		d.Log.Warn("unsolicited inventory failed", "error", Detail(err))
	}
}
