// Package restore runs the restore operations of stage 10 (docs/dev/stage10-design.md):
// create a volume or a network with the settings the central read from the definition,
// write a data snapshot into volumes or bind folders, check the images of the definition
// stored in a copy, recreate a stack without Portainer from that definition, and set or
// put back the restart policies of a stack.
//
// Rules (specification "Ripristino", "Agente"): closed list of typed operations; names
// are checked against the live Docker state; paths only come from the copy (never from
// the central); the agent never writes into a volume or folder used by a running
// container, nor into one used by a container outside the stack; the repository is
// read-only (restic --no-lock, spikes/stage0 E4).
//
// These are long operations: one at a time (BUSY otherwise), run on a context detached
// from the channel (a dropped connection does not stop a restore half-way), bounded by
// their own timeout; Operation.deadline_unix_ms is only the delivery deadline. Results are
// written to the stage 6 journal (kind = the operation type, no secret) and reported in
// every Resync until the central acknowledges them (BackupResultAck), also after an agent
// restart; without a journal (unit tests) they are kept in memory (24 h, at most 50).
//
// The same executor runs the stage 10 central-side operations (docs/dev/stage10-central-
// design.md): restore.data.check and restore.stack.check (the checks of restore.data and
// restore.stack.recreate, nothing written), and stack.stop / stack.start, which hold a
// stack stopped between two operations (hold.go, stackops.go).
package restore

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	"ferryway/agent/internal/longslot"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
)

// Operation types handled here.
const (
	TypeVolumeCreate  = "restore.volume.create"
	TypeNetworkCreate = "restore.network.create"
	TypeData          = "restore.data"
	TypeImagesCheck   = "restore.images.check"
	TypeStackRecreate = "restore.stack.recreate"
	TypeRestartPolicy = "restore.restart_policy"
	TypeDataCheck     = "restore.data.check"
	TypeStackCheck    = "restore.stack.check"
	TypeStackStop     = "stack.stop"
	TypeStackStart    = "stack.start"
	// TypeTest is phase 3 (restoretest.go).
	TypeTest = "restore.test"
)

// TypePrefix is the common prefix of the operation types of this package.
const TypePrefix = "restore."

// Default and maximum run times.
const (
	maxDataTimeout       = 24 * time.Hour
	defaultImageTimeout  = 30 * time.Minute
	maxImageTimeout      = 6 * time.Hour
	defaultRecreateTime  = 60 * time.Minute
	maxRecreateTime      = 6 * time.Hour
	quickTimeout         = 2 * time.Minute
	defaultDataCheckTime = 10 * time.Minute
	shutdownGrace        = 3 * time.Second // SIGINT to SIGKILL when the agent stops (docker stop waits 10 s by default)
	defaultHealth        = 300 * time.Second
	maxHealth            = 60 * time.Minute
	rememberedIDs        = 1000
	maxKeptResults       = 50
	keptResultsFor       = 24 * time.Hour
	maxDetailLen         = 200
	maxOperationIDLen    = 128
)

// Sender sends one frame; safe for concurrent use.
type Sender = func(*agentv1.Frame) error

// Executor runs the restore operations. One per agent.
type Executor struct {
	API      API
	Scanner  *inventory.Scanner
	Identity func() (*state.Identity, error) // the node's client certificate for restic
	Log      *slog.Logger
	Now      func() time.Time
	StateDir string // the agent's state directory: journal of the policies SET_NO replaced

	// Service containers. Production leaves these empty: the agent's own image and binary.
	HelperImage  string        // image of the service containers; "" = the agent's own image
	HelperCmd    []string      // entrypoint; nil = {AgentBinary, HelperCommand}
	HelperMounts []mount.Mount // extra mounts given to every service container
	NamePrefix   string        // "ferryway-svc-"
	StopGrace    time.Duration // SIGINT then SIGKILL after this (15 s)
	// Slot is the node's long-operation slot, shared with the backup; nil: only
	// one restore at a time.
	Slot *longslot.Slot
	Poll time.Duration // container state polling (1 s)
	// Stability is the health rule's window (stage 6: 10 s): a container counts as up
	// once it has been up, with the same restart count and start time, this long.
	Stability time.Duration
	// Journal is the stage 6 journal: results and stack holds survive an agent restart.
	// nil: results in memory, holds in memory (unit tests).
	Journal *backup.Journal
	// Logs numbers and sends the step messages of these operations as LogLines (stage
	// 10 integrator note 5); nil: Progress only.
	Logs *backup.LogBook
	// HoldTick is how often the holds are checked (idle timeout, pruning): 30 s.
	HoldTick time.Duration

	holdMu     sync.Mutex
	memHolds   map[string]*backup.Entry // holds without a journal (unit tests)
	lastBusy   time.Time                // the slot was last seen busy
	lastPrune  time.Time
	unfinished []string // relocate stops cut by a restart, still to finish (recoverHolds)

	// helper replaces the service container in unit tests (package-internal).
	helper func(ctx context.Context, own *inventory.Container, s *svcSpec) (*HelperResult, error)

	policyOnce sync.Once
	policies   *policyStore

	extMu sync.Mutex
	ext   map[string]Extension // phase 2 types (Register)

	mu       sync.Mutex
	running  string
	cancel   context.CancelFunc
	stopping bool          // Shutdown called: no new operation, short stop grace
	keep     string        // operation id Shutdown does not cancel (a relocate stop past its hold)
	idle     chan struct{} // closed when the running operation ends
	seen     map[string]bool
	order    []string
	kept     []*kept
	latest   Sender
}

type kept struct {
	result *agentv1.OperationResult
	at     time.Time
}

// opSpec describes one operation type.
type opSpec struct {
	validate func(op *agentv1.Operation) error
	timeout  func(op *agentv1.Operation) time.Duration
	run      func(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error)
}

var specs = map[string]opSpec{
	TypeVolumeCreate:  {validate: validateVolumeCreate, timeout: fixed(quickTimeout), run: runVolumeCreate},
	TypeNetworkCreate: {validate: validateNetworkCreate, timeout: fixed(quickTimeout), run: runNetworkCreate},
	TypeData:          {validate: validateData, timeout: dataTimeout, run: runData},
	TypeImagesCheck:   {validate: validateImagesCheck, timeout: imagesTimeout, run: runImagesCheck},
	TypeStackRecreate: {validate: validateRecreate, timeout: recreateTimeout, run: runRecreate},
	TypeRestartPolicy: {validate: validateRestartPolicy, timeout: fixed(quickTimeout), run: runRestartPolicy},
	TypeDataCheck:     {validate: validateData, timeout: fixed(defaultDataCheckTime), run: runData},
	TypeStackCheck:    {validate: validateRecreate, timeout: recreateTimeout, run: runRecreate},
	TypeStackStop:     {validate: validateStackStop, timeout: stackStopTimeout, run: runStackStop},
	TypeStackStart:    {validate: validateStackStart, timeout: stackStartTimeout, run: runStackStart},
	TypeTest:          {validate: validateTest, timeout: testTimeout, run: runTest},
}

func fixed(d time.Duration) func(*agentv1.Operation) time.Duration {
	return func(*agentv1.Operation) time.Duration { return d }
}

// bounded returns s seconds within (0, max], or def when s is 0.
func bounded(s uint32, def, max time.Duration) time.Duration {
	if s == 0 {
		return def
	}
	d := time.Duration(s) * time.Second
	if d > max {
		return max
	}
	return d
}

// Handles reports whether t is one of this package's operation types (unknown restore.*
// types are answered UNKNOWN_TYPE here).
func (e *Executor) Handles(t string) bool {
	if _, ok := e.extension(t); ok {
		return true
	}
	return strings.HasPrefix(t, TypePrefix) || t == TypeStackStop || t == TypeStackStart
}

// isStackType reports the stack.stop and stack.start operations (StackFailure codes).
func isStackType(t string) bool { return t == TypeStackStop || t == TypeStackStart }

func (e *Executor) now() time.Time {
	if e.Now != nil {
		return e.Now()
	}
	return time.Now()
}

func (e *Executor) policyStore() *policyStore {
	e.policyOnce.Do(func() { e.policies = &policyStore{dir: e.StateDir} })
	return e.policies
}

func (e *Executor) log() *slog.Logger {
	if e.Log != nil {
		return e.Log
	}
	return slog.New(slog.DiscardHandler)
}

// Handle answers one restore operation. connCtx ends with the connection; the operation
// itself runs on a detached context. Call it on its own goroutine.
func (e *Executor) Handle(connCtx context.Context, op *agentv1.Operation, send Sender) {
	id := op.GetOperationId()
	reject := func(reason agentv1.RejectReason, detail string) {
		e.log().Warn("operation rejected", "operation_id", id, "type", op.GetType(), "reason", reason.String())
		_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationRejected{OperationRejected: &agentv1.OperationRejected{
			OperationId: id, Reason: reason, Detail: detail,
		}}})
	}
	if id == "" || len(id) > maxOperationIDLen {
		reject(agentv1.RejectReason_REJECT_REASON_INVALID, "invalid operation id")
		return
	}
	spec, ok := specs[op.GetType()]
	if x, isExt := e.extension(op.GetType()); isExt {
		spec, ok = opSpec{validate: x.Validate, timeout: x.Timeout,
			run: func(ctx context.Context, _ *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
				return x.Run(ctx, &Op{r: r}, op)
			}}, true
	}
	if !ok {
		reject(agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE, "operation type not supported by this agent version")
		return
	}
	if op.GetDeadlineUnixMs() <= 0 {
		reject(agentv1.RejectReason_REJECT_REASON_INVALID, "deadline missing")
		return
	}
	if !time.UnixMilli(op.GetDeadlineUnixMs()).After(e.now()) {
		reject(agentv1.RejectReason_REJECT_REASON_EXPIRED, "deadline already passed")
		return
	}
	if err := spec.validate(op); err != nil {
		reject(agentv1.RejectReason_REJECT_REASON_INVALID, bound(err.Error()))
		return
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(connCtx), spec.timeout(op))
	defer cancel()
	if reason, detail, ok := e.admit(id, cancel, send); !ok {
		reject(reason, detail)
		return
	}
	defer e.release()
	if !isStackType(op.GetType()) {
		// stack.stop writes its own entry (the hold) before anything changes.
		e.journalStart(id, op.GetType(), "")
	}
	e.logOpen(id, op)
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationAccepted{OperationAccepted: &agentv1.OperationAccepted{OperationId: id}}})

	start := e.now()
	r := &run{id: id, send: send, e: e, opType: op.GetType()}
	res, err := spec.run(ctx, e, r, op)
	if errors.Is(err, ErrLeftOpen) {
		e.log().Info("operation left to the next agent", "operation_id", id, "type", op.GetType())
		return
	}
	out := e.finish(ctx, op.GetType(), id, res, err)
	e.log().Info("operation finished", "operation_id", id, "type", op.GetType(), "outcome", out.GetOutcome().String(),
		"detail", out.GetDetail(), "duration_ms", e.now().Sub(start).Milliseconds())
	r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "finished: %s %s", strings.TrimPrefix(out.GetOutcome().String(), "OPERATION_OUTCOME_"), out.GetDetail())
	e.journalFinish(op.GetType(), out)
	e.deliver(out, send)
}

// admit reserves the id and the long-operation slot, and records the id on disk.
func (e *Executor) admit(id string, cancel context.CancelFunc, send Sender) (agentv1.RejectReason, string, bool) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.seen == nil {
		e.seen = map[string]bool{}
	}
	if send != nil {
		e.latest = send
	}
	if e.seen[id] {
		return agentv1.RejectReason_REJECT_REASON_DUPLICATE, "operation id already executed", false
	}
	if done, err := e.executedBefore(id); err != nil {
		e.log().Warn("restore id record unreadable", "operation_id", id, "error", err.Error())
		return agentv1.RejectReason_REJECT_REASON_BUSY, "the agent cannot read its state directory", false
	} else if done {
		return agentv1.RejectReason_REJECT_REASON_DUPLICATE, "operation id already executed", false
	}
	if e.stopping {
		return agentv1.RejectReason_REJECT_REASON_BUSY, "the agent is stopping", false
	}
	if e.running != "" {
		return agentv1.RejectReason_REJECT_REASON_BUSY, "a restore operation is already running", false
	}
	if !e.Slot.Acquire(id) {
		return agentv1.RejectReason_REJECT_REASON_BUSY, "another long operation is running", false
	}
	// Recorded before OperationAccepted: after an agent restart the same id is a DUPLICATE.
	if err := e.recordExecuted(id); err != nil {
		e.Slot.Release(id)
		e.log().Warn("restore id not recorded", "operation_id", id, "error", err.Error())
		return agentv1.RejectReason_REJECT_REASON_BUSY, "the agent cannot write its state directory", false
	}
	e.running, e.cancel, e.idle = id, cancel, make(chan struct{})
	e.seen[id] = true
	e.order = append(e.order, id)
	if len(e.order) > rememberedIDs {
		delete(e.seen, e.order[0])
		e.order = e.order[1:]
	}
	return 0, "", true
}

func (e *Executor) release() {
	e.mu.Lock()
	if e.idle != nil {
		close(e.idle)
	}
	e.Slot.Release(e.running)
	e.running, e.cancel, e.idle = "", nil, nil
	e.mu.Unlock()
}

// Shutdown is called when the agent stops: it refuses new operations, cancels the
// running one (its service container gets SIGINT, then a short grace, then is removed:
// a restore must not go on writing after the agent is gone) and waits until its result
// is delivered and kept, or ctx ends. Call it before the channel closes, so the result
// can still reach the central; until the journal (integrator note 2) the log line is the
// local record.
func (e *Executor) Shutdown(ctx context.Context) {
	e.mu.Lock()
	e.stopping = true
	id, idle := e.running, e.idle
	keep := id != "" && e.keep == id
	if e.cancel != nil && !keep {
		e.cancel()
	}
	e.mu.Unlock()
	if idle == nil {
		return
	}
	if keep {
		e.log().Warn("agent stopping: the stack stop goes on; the next start finishes what is left", "operation_id", id)
	} else {
		e.log().Warn("agent stopping: restore operation cancelled", "operation_id", id)
	}
	select {
	case <-idle:
	case <-ctx.Done():
		e.log().Warn("agent stopping: restore operation still ending", "operation_id", id)
	}
}

// keepOnShutdown marks the running operation id as one Shutdown must not cancel ("" clears).
func (e *Executor) keepOnShutdown(id string) {
	e.mu.Lock()
	e.keep = id
	e.mu.Unlock()
}

func (e *Executor) isStopping() bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.stopping
}

// Recover removes the restore service containers left by a previous run of the agent
// (stopped or crashed during an operation): restic must never keep writing into a volume
// the agent no longer follows. Only containers with the restore label: the backup's
// service containers carry the same operation label and have their own sweep. Then the
// temporary volumes of an interrupted restore test (restoretest.go). Call it at
// start, before the channel opens.
func (e *Executor) Recover(ctx context.Context) (int, error) {
	list, err := e.API.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		return 0, err
	}
	n := 0
	var failed error
	for _, it := range list.Items {
		c, err := e.API.ContainerInspect(ctx, it.ID, client.ContainerInspectOptions{})
		if err != nil || c.Container.Config == nil {
			continue
		}
		l := c.Container.Config.Labels
		if l[inventory.LabelFerryway] != "service" || l[LabelRestore] != "true" || l[LabelOperation] == "" {
			continue
		}
		if _, err := e.API.ContainerRemove(ctx, it.ID, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true}); err != nil {
			if !cerrdefs.IsNotFound(err) {
				failed = errors.Join(failed, err)
			}
			continue
		}
		e.log().Warn("leftover restore service container removed", "operation_id", l[LabelOperation])
		n++
	}
	// After their containers: a volume in use cannot be removed.
	e.sweepTestVolumes(ctx)
	return n, failed
}

// Cancel cancels the running operation with that id; other ids are ignored.
func (e *Executor) Cancel(id string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.running == id && e.cancel != nil {
		e.cancel()
	}
}

// Running returns the id of the running restore operation, "" if none.
func (e *Executor) Running() string {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.running
}

// finish turns the run's outcome into the OperationResult.
func (e *Executor) finish(ctx context.Context, opType, id string, res *agentv1.OperationResult, err error) *agentv1.OperationResult {
	if res == nil {
		res = &agentv1.OperationResult{}
	}
	res.OperationId = id
	if isStackType(opType) {
		return finishStack(ctx, opType, res, err, e.isStopping())
	}
	if x, ok := e.extension(opType); ok {
		return e.finishExt(ctx, x, res, err)
	}
	var fe *failErr
	switch {
	case err == nil:
		res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
		setFailure(res, agentv1.RestoreFailure_RESTORE_FAILURE_NONE)
	case errors.Is(ctx.Err(), context.DeadlineExceeded):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT, "timed_out"
		setFailure(res, agentv1.RestoreFailure_RESTORE_FAILURE_TIMED_OUT)
	case errors.Is(ctx.Err(), context.Canceled):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED, "cancelled"
		if e.isStopping() {
			res.Detail = "cancelled: agent_stopping"
		}
		setFailure(res, agentv1.RestoreFailure_RESTORE_FAILURE_CANCELLED)
	case errors.As(err, &fe):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, bound(fe.Error())
		setFailure(res, fe.code)
	default:
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, bound("docker: "+firstLine(err.Error()))
		setFailure(res, agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER)
	}
	return res
}

// finishExt maps the outcome of an extension operation; the extension writes its typed
// failure and the detail of a failed run.
func (e *Executor) finishExt(ctx context.Context, x Extension, res *agentv1.OperationResult, err error) *agentv1.OperationResult {
	switch {
	case err == nil:
		res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
	case errors.Is(ctx.Err(), context.DeadlineExceeded):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT, "timed_out"
		err = context.DeadlineExceeded
	case errors.Is(ctx.Err(), context.Canceled):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED, "cancelled"
		if e.isStopping() {
			res.Detail = "cancelled: agent_stopping"
		}
		err = context.Canceled
	default:
		res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
	}
	x.Finish(res, err)
	res.Detail = bound(res.GetDetail())
	return res
}

// deliver sends the result on the operation's connection, else on the latest one; it
// is kept for the Resync frames of the retention window either way.
func (e *Executor) deliver(res *agentv1.OperationResult, send Sender) {
	frame := &agentv1.Frame{Body: &agentv1.Frame_OperationResult{OperationResult: res}}
	ok := send != nil && send(frame) == nil
	if !ok {
		e.mu.Lock()
		latest := e.latest
		e.mu.Unlock()
		if latest != nil {
			ok = latest(frame) == nil
		}
	}
	if !ok {
		e.log().Warn("operation result not delivered: kept for the next resync", "operation_id", res.GetOperationId())
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	e.kept = append(e.kept, &kept{result: res, at: e.now()})
	e.pruneLocked()
}

func (e *Executor) pruneLocked() {
	now := e.now()
	out := e.kept[:0]
	for _, k := range e.kept {
		if now.Sub(k.at) < keptResultsFor {
			out = append(out, k)
		}
	}
	if len(out) > maxKeptResults {
		out = out[len(out)-maxKeptResults:]
	}
	e.kept = out
}

// run is the context of one running operation.
type run struct {
	id     string
	send   Sender
	e      *Executor
	opType string
	// lastStep is the last step announced, so a step is logged once (run goroutine only).
	lastStep string
}

// progress sends a Progress frame on the latest connection (a reconnect during a long
// restore moves the frames to the new one); failures are ignored (the channel may be down).
func (r *run) progress(step string, percent int32) {
	send := r.send
	r.e.mu.Lock()
	if r.e.latest != nil {
		send = r.e.latest
	}
	r.e.mu.Unlock()
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_Progress{Progress: &agentv1.Progress{
		OperationId: r.id, Step: step, Percent: percent,
	}}})
	if step != r.lastStep {
		r.lastStep = step
		r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "step: %s", step)
	}
}

// failErr is a typed failure: the code goes into the typed result, the text into detail.
type failErr struct {
	code   agentv1.RestoreFailure
	detail string
}

func (f *failErr) Error() string { return f.detail }

// fail builds a failErr whose detail is "<code>" or "<code>: <what>". what must only hold
// object names or codes, never secrets, file content or Compose output.
func fail(code agentv1.RestoreFailure, what string) error {
	d := failureCode(code)
	if what != "" {
		d += ": " + what
	}
	return &failErr{code: code, detail: d}
}

func failureCode(code agentv1.RestoreFailure) string {
	return strings.ToLower(strings.TrimPrefix(code.String(), "RESTORE_FAILURE_"))
}

// setFailure writes the failure code into the typed result, creating an empty typed
// result for the type when the run returned none.
func setFailure(res *agentv1.OperationResult, code agentv1.RestoreFailure) {
	switch t := res.GetTypedResult().(type) {
	case *agentv1.OperationResult_RestoreVolumeCreate:
		t.RestoreVolumeCreate.Failure = code
	case *agentv1.OperationResult_RestoreNetworkCreate:
		t.RestoreNetworkCreate.Failure = code
	case *agentv1.OperationResult_RestoreData:
		t.RestoreData.Failure = code
	case *agentv1.OperationResult_RestoreImagesCheck:
		t.RestoreImagesCheck.Failure = code
	case *agentv1.OperationResult_RestoreStackRecreate:
		t.RestoreStackRecreate.Failure = code
	case *agentv1.OperationResult_RestoreRestartPolicy:
		t.RestoreRestartPolicy.Failure = code
	case *agentv1.OperationResult_RestoreDataCheck:
		t.RestoreDataCheck.Failure = code
	case *agentv1.OperationResult_RestoreStackCheck:
		t.RestoreStackCheck.Failure = code
	case *agentv1.OperationResult_RestoreTest:
		t.RestoreTest.Failure = code
	}
}

func bound(s string) string {
	s = firstLine(s)
	if len(s) > maxDetailLen {
		s = s[:maxDetailLen] + "..."
	}
	return s
}

func firstLine(s string) string {
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		return s[:i]
	}
	return s
}

// invalid builds a validation error (reported as REJECT_REASON_INVALID).
func invalid(format string, a ...any) error { return fmt.Errorf(format, a...) }
