package backup

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	cerrdefs "github.com/containerd/errdefs"

	"ferryway/agent/internal/inventory"
	"ferryway/agent/internal/longslot"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// TypeBackup is the operation type.
const TypeBackup = "backup"

// Step names and states (design "Steps"; the central adds metadata and close).
const (
	StepPrepare = "prepare"
	StepHot     = "hot"
	StepStop    = "stop"
	StepCopy    = "copy"
	StepStart   = "start"
	StepHealth  = "health"

	StepRunning = "running"
	StepDone    = "done"
	StepFailed  = "failed"
	StepSkipped = "skipped"
)

// Defaults of the service container in the agent image.
const (
	DefaultNamePrefix = "ferryway-backup-"
	DefaultResticPath = "/usr/local/bin/restic"
	DefaultAgentPath  = "/usr/local/bin/ferryway-agent"
	maxUnreadable     = 100
	maxProbeOutput    = 8 << 20
	maxDetail         = 200
	maxResyncResults  = 20
	maxPathText       = 512
	maxStarts         = 3
)

// ServiceConfig describes the service container.
type ServiceConfig struct {
	Image      string   // "" = the agent's own image
	Networks   []string // nil = the agent container's networks
	NamePrefix string   // DefaultNamePrefix
	HelperCmd  []string // {DefaultAgentPath, HelperCommand}
	ResticPath string   // DefaultResticPath
	// ExtraMounts are added read-only (the helper binary when the image is not
	// the agent's own, as in the integration test); empty in production.
	ExtraMounts []Mount
}

// Timing holds the fixed timings of the design ("Timeouts"); zero values take the defaults.
type Timing struct {
	StopGrace        time.Duration // 15 s: restic SIGINT, then SIGKILL (B3)
	Stability        time.Duration // 10 s health stability window (B2)
	Poll             time.Duration // 1 s
	Preflight        time.Duration // 2 min
	ProgressEvery    time.Duration // 2 s
	LogFlush         time.Duration // 1 s
	RetryingLogEvery time.Duration // 30 s
	DockerCall       time.Duration // 5 min, one stop or start request
	ScanTimeout      time.Duration // 60 s
}

func (t *Timing) defaults() {
	def := func(p *time.Duration, v time.Duration) {
		if *p <= 0 {
			*p = v
		}
	}
	def(&t.StopGrace, 15*time.Second)
	def(&t.Stability, 10*time.Second)
	def(&t.Poll, time.Second)
	def(&t.Preflight, 2*time.Minute)
	def(&t.ProgressEvery, 2*time.Second)
	def(&t.LogFlush, time.Second)
	def(&t.RetryingLogEvery, 30*time.Second)
	def(&t.DockerCall, 5*time.Minute)
	def(&t.ScanTimeout, 60*time.Second)
}

// Abort causes.
var (
	errCancelled   = errors.New("cancelled by an administrator")
	errDeadline    = errors.New("downtime limit reached")
	errHotLimit    = errors.New("first pass longer than its limit")
	errUnreachable = errors.New("repository unreachable longer than the grace")
	errJournal     = errors.New("journal write failed")
)

// Executor runs the backup operation: at most one at a time per node, each id
// at most once (the journal keeps every id it accepted), detached from the
// connection that delivered it.
type Executor struct {
	Engine Engine
	// Scan reads the live containers (inventory.Scanner.Scan).
	Scan    func(ctx context.Context) (*inventory.Scan, error)
	Journal *Journal
	Clock   Clock
	Log     *slog.Logger
	// NodeID returns the node id (restic --host and the fw-node tag).
	NodeID func() string
	// RepositoryBase is the central's agent endpoint: repository URLs must be on it.
	RepositoryBase *url.URL
	// TLS returns the central CA and the node certificate with its key (PEM),
	// handed to restic through the service container's stdin. nil: none.
	TLS     func() (caPEM, clientPEM []byte, err error)
	Service ServiceConfig
	Timing  Timing
	// Slot is the node's long-operation slot, shared with the restore
	// operations; nil: this executor's own rule only.
	Slot *longslot.Slot
	// Held reports a stack held stopped by a stack.stop (stage 10): a backup would
	// start it again, so it is refused (INVALID, stack_held). nil: no hold.
	Held func(stackKey string) bool
	// RelocateHold reports that holdID is the active RELOCATE hold of stackKey (phase 2:
	// a FINAL migration.copy needs it). nil: no hold is ever active.
	RelocateHold func(stackKey, holdID string) bool

	link   Link
	logs   *LogBook
	health *HealthWaiter

	once     sync.Once
	mu       sync.Mutex
	rootCtx  context.Context
	current  *run
	reserved bool
	// pendingID is the operation being admitted while reserved; a cancel that
	// arrives then sets pendingCancel and is applied when the run starts.
	pendingID     string
	pendingCancel bool
	results       map[string]*agentv1.OperationResult // finished, not acknowledged
	wg            sync.WaitGroup
}

type run struct {
	id       string
	p        *agentv1.BackupParams
	settings Settings
	plan     *Plan
	entry    *Entry
	warnings []string
	measured *Measure      // weight and read speed of the data, once asked for
	expected time.Duration // time stopped, when over the limit; weight is what must be read
	weight   uint64

	ctx   context.Context // ends on cancel, downtime limit, unreachable repository, shutdown
	abort context.CancelCauseFunc

	mu            sync.Mutex
	copyEnded     bool
	copyOK        bool
	cancelled     bool
	retryingSince time.Time
	lastRetryAt   time.Time
	lastRetryLog  time.Time
	lastProgress  time.Time
	progressMark  [2]uint64
	progressStep  string
	unreadable    []string
	unreadableN   uint32
	lastExitErr   string
	summary       *Summary

	// migration.copy (phase 2): never stops or starts a container; nil for a backup.
	mig *migrationRun

	// Run goroutine only.
	probeKilled bool     // the preflight probe needed SIGKILL: a lock may be left
	image       string   // service container image and networks, resolved once
	networks    []string // at the preflight (no Docker scan after the stop)
}

func (e *Executor) init() {
	e.once.Do(func() {
		e.Timing.defaults()
		if e.Clock == nil {
			e.Clock = realClock{}
		}
		if e.Log == nil {
			e.Log = slog.New(slog.DiscardHandler)
		}
		if e.Service.NamePrefix == "" {
			e.Service.NamePrefix = DefaultNamePrefix
		}
		if len(e.Service.HelperCmd) == 0 {
			e.Service.HelperCmd = []string{DefaultAgentPath, HelperCommand}
		}
		if e.Service.ResticPath == "" {
			e.Service.ResticPath = DefaultResticPath
		}
		e.logs = &LogBook{Journal: e.Journal, Link: &e.link, Clock: e.Clock, Log: e.Log}
		e.health = &HealthWaiter{Inspect: e.Engine.Inspect, Clock: e.Clock, Poll: e.Timing.Poll, Window: e.Timing.Stability}
		e.results = map[string]*agentv1.OperationResult{}
		e.rootCtx = context.Background()
	})
}

// Start begins the background work (log flushing). Operations run on ctx: when
// it ends, a running copy is interrupted and the stack restarted (on a context
// of its own), and the outcome is "interrupted". Call Wait after ctx ended.
func (e *Executor) Start(ctx context.Context) {
	e.init()
	e.mu.Lock()
	e.rootCtx = ctx
	e.mu.Unlock()
	e.wg.Add(1)
	go func() {
		defer e.wg.Done()
		e.logs.Run(ctx, e.Timing.LogFlush)
	}()
}

// Wait waits for the running operation and the background work to end.
func (e *Executor) Wait() { e.wg.Wait() }

// CurrentOperation returns the id of the running operation, "" if none.
func (e *Executor) CurrentOperation() string {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.current != nil {
		return e.current.id
	}
	return ""
}

// ---------------------------------------------------------------- admission

func reject(send Sender, id string, reason agentv1.RejectReason, detail string) {
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationRejected{OperationRejected: &agentv1.OperationRejected{
		OperationId: id, Reason: reason, Detail: clip(detail, maxDetail),
	}}})
}

// Handle admits a backup operation and starts it on its own goroutine. Order
// of the checks: DUPLICATE, EXPIRED, BUSY, then the parameters. A rejection
// leaves no journal entry, so the central may send the same id again (BUSY).
func (e *Executor) Handle(op *agentv1.Operation, send Sender) {
	e.init()
	id := op.GetOperationId()
	if !ValidID(id) {
		reject(send, id, agentv1.RejectReason_REJECT_REASON_INVALID, "invalid operation id")
		return
	}
	e.mu.Lock()
	// An id still being admitted is the same operation, not another one: DUPLICATE, so the
	// central waits for the Resync instead of requeueing it and ending its grant (BUSY).
	if e.Journal.Has(id) || e.results[id] != nil || (e.current != nil && e.current.id == id) ||
		(e.reserved && e.pendingID == id) {
		e.mu.Unlock()
		reject(send, id, agentv1.RejectReason_REJECT_REASON_DUPLICATE, "operation id already executed")
		return
	}
	if d := op.GetDeadlineUnixMs(); d <= 0 || !time.UnixMilli(d).After(e.Clock.Now()) {
		e.mu.Unlock()
		reject(send, id, agentv1.RejectReason_REJECT_REASON_EXPIRED, "deadline missing or already passed")
		return
	}
	if e.current != nil || e.reserved || !e.Slot.Acquire(id) {
		e.mu.Unlock()
		reject(send, id, agentv1.RejectReason_REJECT_REASON_BUSY, "another long operation is running")
		return
	}
	e.reserved, e.pendingID, e.pendingCancel = true, id, false
	rootCtx := e.rootCtx
	e.mu.Unlock()
	release := func() {
		e.mu.Lock()
		e.reserved, e.pendingID, e.pendingCancel = false, "", false
		e.mu.Unlock()
		e.Slot.Release(id)
	}

	p := op.GetBackup()
	var mig *migrationRun
	var err error
	if op.GetType() == TypeMigrationCopy {
		mig, err = validateMigrationCopy(op.GetMigrationCopy())
		p = op.GetMigrationCopy().GetBackup()
	}
	settings, verr := ValidateShape(p, e.RepositoryBase)
	if err == nil {
		err = verr
	}
	if err == nil && (e.NodeID == nil || e.NodeID() == "") {
		err = invalid("node id unknown")
	}
	// A migration copy on a held stack is decided by its mode, in the run (a typed failure).
	if err == nil && mig == nil && e.Held != nil && e.Held(p.GetStackKey()) {
		err = invalid("stack_held: the stack is held stopped by a restore")
	}
	if err != nil {
		release()
		e.Log.Warn("backup rejected", "operation_id", id, "reason", err.Error())
		reject(send, id, agentv1.RejectReason_REJECT_REASON_INVALID, err.Error())
		return
	}
	var plan *Plan
	var planErr error
	sctx, cancel := context.WithTimeout(rootCtx, e.Timing.ScanTimeout)
	root, rerr := e.Engine.DockerRootDir(sctx)
	scan, serr := e.Scan(sctx)
	cancel()
	switch {
	case rerr != nil || serr != nil:
		planErr = errors.New("docker not reachable")
	default:
		plan, planErr = BuildPlan(scan, p, root)
	}
	if planErr == nil {
		vctx, vcancel := context.WithTimeout(rootCtx, e.Timing.ScanTimeout)
		planErr = CheckVolumes(vctx, e.Engine, plan, root)
		vcancel()
	}
	var inv *InvalidError
	if errors.As(planErr, &inv) {
		release()
		e.Log.Warn("backup rejected", "operation_id", id, "reason", inv.Reason)
		reject(send, id, agentv1.RejectReason_REJECT_REASON_INVALID, inv.Reason)
		return
	}

	r := &run{id: id, p: p, settings: settings, plan: plan, mig: mig}
	r.ctx, r.abort = context.WithCancelCause(rootCtx)
	r.entry = &Entry{OperationID: id, Kind: TypeBackup, StackKey: p.GetStackKey(), State: StatePreparing,
		HealthTimeoutS: uint32(settings.HealthTimeout / time.Second)}
	if mig != nil {
		r.entry.Kind, r.entry.Mode, r.entry.HoldID, r.entry.MigrationID = TypeMigrationCopy, mig.modeName(), mig.holdID, mig.migrationID
	}
	if plan != nil {
		r.entry.Containers = journalContainers(plan)
	}
	jerr := e.Journal.Create(r.entry)
	e.mu.Lock()
	cancelled := e.pendingCancel
	e.reserved, e.pendingID, e.pendingCancel = false, "", false
	e.current = r
	e.mu.Unlock()
	e.logs.Open(id, p.GetRepositoryPassword())
	if cancelled {
		r.mu.Lock()
		r.cancelled = true
		r.mu.Unlock()
		e.logs.Add(id, agentv1.LogLevel_LOG_LEVEL_WARN, "cancel requested by an administrator")
		r.abort(errCancelled)
	}
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationAccepted{OperationAccepted: &agentv1.OperationAccepted{OperationId: id}}})
	e.Log.Info("backup accepted", "operation_id", id, "stack", p.GetStackKey())

	e.wg.Add(1)
	go func() {
		defer e.wg.Done()
		defer r.abort(nil)
		switch {
		case jerr != nil:
			e.Log.Error("journal write failed: the stack is not touched", "operation_id", id, "error", jerr.Error())
			e.finishEarly(r, agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL, "journal_write_failed", false)
		case cause(r) != nil:
			f, detail := abortFailure(cause(r))
			e.finishEarly(r, f, detail, true)
		case errors.Is(planErr, ErrStackChanged):
			e.finishEarly(r, agentv1.BackupFailure_BACKUP_FAILURE_STACK_CHANGED, "stack_changed", true)
		case planErr != nil:
			e.finishEarly(r, agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED, "docker_unreachable", true)
		case mig != nil:
			e.executeMigration(r)
		default:
			e.execute(r)
		}
	}()
}

func journalContainers(plan *Plan) []JContainer {
	pos := map[string]int{}
	for i, id := range plan.Order.Start {
		pos[id] = i
	}
	var out []JContainer
	for _, m := range plan.Members {
		o, ok := pos[m.ID]
		if !ok {
			o = -1
		}
		out = append(out, JContainer{ID: m.ID, Name: m.Name, WasRunning: m.Running, RestartPolicy: plan.Policies[m.ID],
			Order: o, Waits: plan.Order.Waits[m.ID]})
	}
	slices.SortStableFunc(out, func(a, b JContainer) int { return a.Order - b.Order })
	return out
}

// refreshPlan scans the stack again just before the stop. A container started
// or stopped since admission is taken as it is now (the cold copy stops what
// runs, the restart starts only what ran); a container added, removed or
// recreated (new id), or a mount gone, fails the run with STACK_CHANGED.
func (e *Executor) refreshPlan(r *run) (agentv1.BackupFailure, string) {
	ctx, cancel := context.WithTimeout(r.ctx, e.Timing.ScanTimeout)
	defer cancel()
	root, rerr := e.Engine.DockerRootDir(ctx)
	scan, serr := e.Scan(ctx)
	if c := cause(r); c != nil {
		return abortFailure(c)
	}
	if rerr != nil || serr != nil {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "docker not reachable before the stop")
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED, "docker_unreachable"
	}
	plan, err := BuildPlan(scan, r.p, root)
	if err != nil {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "the stack changed before the stop: %s", short(err))
		return agentv1.BackupFailure_BACKUP_FAILURE_STACK_CHANGED, "stack_changed"
	}
	fresh := journalContainers(plan)
	ids := func(cs []JContainer) []string {
		out := make([]string, 0, len(cs))
		for _, c := range cs {
			out = append(out, c.ID)
		}
		slices.Sort(out)
		return out
	}
	if !slices.Equal(ids(fresh), ids(r.entry.Containers)) {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "a container of the stack was recreated before the stop")
		return agentv1.BackupFailure_BACKUP_FAILURE_STACK_CHANGED, "stack_changed"
	}
	was := map[string]bool{}
	for _, c := range r.entry.Containers {
		was[c.ID] = c.WasRunning
	}
	for _, c := range fresh {
		if c.WasRunning != was[c.ID] {
			state := "stopped"
			if c.WasRunning {
				state = "started"
			}
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "%s was %s before the stop: following its current state", c.Name, state)
		}
	}
	for _, w := range plan.Order.Warnings {
		if w = clip(w, maxDetail); !slices.Contains(r.warnings, w) {
			r.warnings = append(r.warnings, w)
		}
	}
	r.plan = plan
	r.entry.Containers = fresh // journaled by the save before the first stop
	return agentv1.BackupFailure_BACKUP_FAILURE_NONE, ""
}

// Cancel asks the running operation to stop (design "Cancel"). An operation
// still in admission (the Docker scan) is cancelled as soon as it starts, before
// anything is touched. It returns false when id is neither running nor admitted.
func (e *Executor) Cancel(id string) bool {
	e.mu.Lock()
	r := e.current
	if (r == nil || r.id != id) && e.reserved && e.pendingID == id {
		e.pendingCancel = true
		e.mu.Unlock()
		return true
	}
	e.mu.Unlock()
	if r == nil || r.id != id {
		return false
	}
	r.mu.Lock()
	r.cancelled = true
	r.mu.Unlock()
	e.logs.Add(id, agentv1.LogLevel_LOG_LEVEL_WARN, "cancel requested by an administrator")
	r.abort(errCancelled)
	return true
}

// ---------------------------------------------------------------- run

func (e *Executor) logf(r *run, level agentv1.LogLevel, format string, a ...any) {
	e.logs.Add(r.id, level, fmt.Sprintf(format, a...))
}

func (e *Executor) step(r *run, name, state, detail string) {
	e.stepEntry(r.entry, name, state, detail)
}

// stepEntry records a step transition in the entry (journaled with the next
// save, so a recovered result still lists the steps), sends it and logs it.
func (e *Executor) stepEntry(en *Entry, name, state, detail string) {
	detail = clip(detail, maxDetail)
	at := e.Clock.Now().UnixMilli()
	en.Steps = append(en.Steps, StepRecord{Step: name, State: state, At: at, Detail: detail})
	ev := &agentv1.BackupStepEvent{OperationId: en.OperationID, Step: name, State: state, AtUnixMs: at, Detail: detail}
	_ = e.link.Send(&agentv1.Frame{Body: &agentv1.Frame_BackupStepEvent{BackupStepEvent: ev}})
	msg := "step " + name + ": " + state
	if detail != "" {
		msg += " (" + detail + ")"
	}
	level := agentv1.LogLevel_LOG_LEVEL_INFO
	if state == StepFailed {
		level = agentv1.LogLevel_LOG_LEVEL_ERROR
	}
	e.logs.Add(en.OperationID, level, msg)
	e.logs.Flush()
}

func stepsProto(en *Entry) []*agentv1.BackupStepEvent {
	out := make([]*agentv1.BackupStepEvent, 0, len(en.Steps))
	for _, s := range en.Steps {
		out = append(out, &agentv1.BackupStepEvent{OperationId: en.OperationID, Step: s.Step, State: s.State, AtUnixMs: s.At, Detail: s.Detail})
	}
	return out
}

// save writes the entry. Callers that are about to touch the stack (a stop, the
// creation of a service container) must not go on when it fails (B5 write order).
func (e *Executor) save(r *run) error {
	err := e.Journal.Save(r.entry)
	if err != nil {
		e.Log.Error("journal write failed", "operation_id", r.id, "error", err.Error())
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "journal write failed")
	}
	return err
}

func cause(r *run) error {
	if r.ctx.Err() == nil {
		return nil
	}
	return context.Cause(r.ctx)
}

// finishEarly ends an operation before any stop.
func (e *Executor) finishEarly(r *run, f agentv1.BackupFailure, detail string, journaled bool) {
	if !stepDone(r.entry, StepPrepare) {
		e.step(r, StepPrepare, StepFailed, detail)
	}
	skipped := []string{StepStop, StepCopy, StepStart, StepHealth}
	if r.mig != nil {
		skipped = []string{StepCopy}
	}
	for _, s := range skipped {
		e.step(r, s, StepSkipped, "")
	}
	outcome := agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
	switch f {
	case agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED
	case agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED:
		detail = "agent stopping"
	}
	br := &agentv1.BackupResult{Failure: f, ResticExitCode: -1, Steps: stepsProto(r.entry), Warnings: r.warnings,
		StaleLockPossible: r.probeKilled}
	if f == agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_EXPECTED {
		br.ExpectedDowntimeS, br.ExpectedBytes = uint32(min(r.expected.Seconds(), math.MaxUint32)), r.weight
	}
	hotOf(r.entry, br)
	e.finish(r, outcome, detail, br, journaled)
}

func (e *Executor) execute(r *run) {
	plan := r.plan
	for _, w := range plan.Order.Warnings {
		w = clip(w, maxDetail)
		r.warnings = append(r.warnings, w)
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "order: %s", w)
	}
	e.step(r, StepPrepare, StepRunning, "")
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "stack %s: %d containers, %d running; %d volumes, %d binds",
		r.p.GetStackKey(), len(plan.Members), len(plan.Order.Start), len(r.p.GetVolumes()), len(r.p.GetBinds()))

	if c := cause(r); c != nil {
		f, detail := abortFailure(c)
		e.finishEarly(r, f, detail, true)
		return
	}

	// 1. Preflight, stack running.
	if f, detail := e.preflight(r); f != agentv1.BackupFailure_BACKUP_FAILURE_NONE {
		if c := cause(r); c != nil {
			f, detail = abortFailure(c)
		}
		e.finishEarly(r, f, detail, true)
		return
	}
	// The preflight may have lasted minutes: read the stack again, so the stop
	// and the restart follow what runs now, not what ran at admission.
	if f, detail := e.refreshPlan(r); f != agentv1.BackupFailure_BACKUP_FAILURE_NONE {
		e.finishEarly(r, f, detail, true)
		return
	}
	if c := cause(r); c != nil {
		f, detail := abortFailure(c)
		e.finishEarly(r, f, detail, true)
		return
	}
	r.entry.FullCheck = fullCheckOf(r.p)
	if d := e.tooLong(r, nil); d > 0 && cause(r) == nil {
		e.finishEarly(r, agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_EXPECTED, expectedDetail(d), true)
		return
	}
	if c := cause(r); c != nil {
		f, detail := abortFailure(c)
		e.finishEarly(r, f, detail, true)
		return
	}
	e.step(r, StepPrepare, StepDone, "")

	// First pass, stack running; it may last hours, so the stack is read again after it.
	if r.settings.HotLimit > 0 {
		f, detail := e.hotPass(r)
		if f == 0 {
			if f, detail = e.refreshPlan(r); f == agentv1.BackupFailure_BACKUP_FAILURE_NONE {
				f = 0
			}
		}
		if f == 0 {
			if d := e.tooLong(r, r.entry.Hot.Summary); d > 0 {
				f, detail = agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_EXPECTED, expectedDetail(d)
			}
		}
		if c := cause(r); c != nil {
			f, detail = abortFailure(c)
		}
		if f == agentv1.BackupFailure_BACKUP_FAILURE_REPOSITORY_UNREACHABLE {
			// That code tells of a stopped stack; here it still runs.
			f = agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_UNREACHABLE
		}
		if f != 0 {
			e.finishEarly(r, f, detail, true)
			return
		}
	}
	plan = r.plan

	// 2. Stop, in reverse dependency order (B1).
	// The downtime limit counts from here; StoppedAt is stamped with the first
	// stop request (journaled before it is sent).
	now := e.Clock.Now()
	r.entry.State = StateStopping
	r.entry.DowntimeDeadline = now.Add(r.settings.DowntimeLimit)
	r.entry.ServiceContainer = ""
	var failure agentv1.BackupFailure
	var detail string
	journalFailed := func() {
		failure, detail = agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL, "journal_write_failed"
	}
	if e.save(r) != nil {
		// Nothing is stopped without a journal entry that says so.
		r.entry.State, r.entry.StoppedAt, r.entry.DowntimeDeadline = StatePreparing, time.Time{}, time.Time{}
		journalFailed()
	} else {
		e.wg.Add(1)
		go e.downtimeTimer(r)
	}
	e.step(r, StepStop, StepRunning, "")
	for _, id := range plan.Order.Stop {
		if failure != 0 || cause(r) != nil {
			break
		}
		jc := r.container(id)
		jc.StoppedByAgent = true
		first := r.entry.StoppedAt.IsZero()
		if first {
			r.entry.StoppedAt = e.Clock.Now()
		}
		if e.save(r) != nil {
			jc.StoppedByAgent = false
			if first {
				r.entry.StoppedAt = time.Time{}
			}
			journalFailed()
			break
		}
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "stopping %s", jc.Name)
		ctx, cancel := context.WithTimeout(context.WithoutCancel(r.ctx), e.Timing.DockerCall)
		err := e.Engine.Stop(ctx, id)
		cancel()
		if err != nil {
			// The stop may still complete inside Docker: the restart watches it.
			jc.StopFailed = true
			_ = e.save(r)
			failure, detail = agentv1.BackupFailure_BACKUP_FAILURE_STOP, "stop_failed: "+jc.Name
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "could not stop %s: %s", jc.Name, short(err))
			break
		}
	}
	switch {
	case failure != 0:
		e.step(r, StepStop, StepFailed, detail)
	case cause(r) != nil:
		e.step(r, StepStop, StepFailed, "interrupted")
	default:
		e.step(r, StepStop, StepDone, "")
	}

	// 3. Copy.
	if failure == 0 && cause(r) == nil {
		failure, detail = e.copy(r)
	} else {
		e.step(r, StepCopy, StepSkipped, "")
	}
	r.mu.Lock()
	r.copyEnded = true
	r.mu.Unlock()

	// 4-5. Start and health: always, on a context the abort does not end.
	healthy := e.restart(r.entry)

	// Outcome.
	outcome := agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
	r.mu.Lock()
	copyOK := r.copyOK
	r.mu.Unlock()
	if c := cause(r); c != nil && failure == 0 && !copyOK {
		failure, detail = abortFailure(c)
	}
	r.mu.Lock()
	if r.cancelled {
		failure, detail = agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED, "cancelled"
	}
	r.mu.Unlock()
	if !healthy {
		r.warnings = append(r.warnings, "restart_unhealthy")
		if failure == 0 {
			failure, detail = agentv1.BackupFailure_BACKUP_FAILURE_RESTART_UNHEALTHY, "restart_unhealthy"
		}
	}
	switch failure {
	case 0:
		failure = agentv1.BackupFailure_BACKUP_FAILURE_NONE
	case agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED
	case agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_LIMIT:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT
	default:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
	}
	br := e.resultOf(r.entry)
	br.Failure, br.Warnings = failure, r.warnings
	e.finish(r, outcome, detail, br, true)
}

func (r *run) container(id string) *JContainer {
	for i := range r.entry.Containers {
		if r.entry.Containers[i].ID == id {
			return &r.entry.Containers[i]
		}
	}
	return &JContainer{ID: id}
}

func abortFailure(c error) (agentv1.BackupFailure, string) {
	switch {
	case errors.Is(c, errCancelled):
		return agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED, "cancelled"
	case errors.Is(c, errDeadline):
		return agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_LIMIT, "downtime_limit"
	case errors.Is(c, errHotLimit):
		return agentv1.BackupFailure_BACKUP_FAILURE_HOT_PASS, "hot_limit"
	case errors.Is(c, errUnreachable):
		return agentv1.BackupFailure_BACKUP_FAILURE_REPOSITORY_UNREACHABLE, "repository_unreachable"
	default:
		return agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED, "interrupted"
	}
}

// downtimeTimer interrupts the stop or the copy at the downtime limit (B6). The
// restart and the health wait come after the limit and are never cut by it.
func (e *Executor) downtimeTimer(r *run) {
	defer e.wg.Done()
	d := r.entry.DowntimeDeadline.Sub(e.Clock.Now())
	select {
	case <-r.ctx.Done():
	case <-e.Clock.After(max(d, 0)):
		r.mu.Lock()
		ended := r.copyEnded
		r.mu.Unlock()
		if !ended {
			what, limit := "interrupting the copy and restarting the stack", "downtime limit"
			switch {
			case r.mig != nil && r.mig.final():
				what = "interrupting the copy (the stack stays stopped)"
			case r.mig != nil:
				what, limit = "interrupting the copy (the stack keeps running)", "time limit"
			}
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "%s of %s reached: %s", limit, r.settings.DowntimeLimit, what)
			r.abort(errDeadline)
		}
	}
}

// ---------------------------------------------------------------- service container

func (e *Executor) helperInput(password string) ([]byte, error) {
	in := HelperInput{Password: password}
	if e.TLS != nil {
		ca, cl, err := e.TLS()
		if err != nil {
			return nil, err
		}
		in.CAPEM, in.ClientPEM = string(ca), string(cl)
	}
	return json.Marshal(in)
}

func (e *Executor) serviceTarget(ctx context.Context) (image string, networks []string, err error) {
	image, networks = e.Service.Image, e.Service.Networks
	if image != "" && networks != nil {
		return image, networks, nil
	}
	scan, err := e.Scan(ctx)
	if err != nil {
		return "", nil, err
	}
	if scan.Own == nil {
		return "", nil, errors.New("own container not found")
	}
	if image == "" {
		image = scan.Own.Inspect.Image
	}
	if networks == nil {
		if ns := scan.Own.Inspect.NetworkSettings; ns != nil {
			for n := range ns.Networks {
				networks = append(networks, n)
			}
		}
		slices.Sort(networks)
	}
	return image, networks, nil
}

// startService records the container name in the journal, then creates it (B5 write order).
func (e *Executor) startService(r *run, suffix string, args []string, mounts []Mount) (Service, error) {
	stdin, err := e.helperInput(r.p.GetRepositoryPassword())
	if err != nil {
		return nil, errors.New("node certificate not readable")
	}
	cmd := append(slices.Clone(e.Service.HelperCmd), e.Service.ResticPath, "--repo", ResticRepository(r.p.GetRepositoryUrl()))
	return e.runContainer(r, suffix, append(cmd, args...), stdin, mounts)
}

func (e *Executor) runContainer(r *run, suffix string, cmd []string, stdin []byte, mounts []Mount) (Service, error) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.ctx), e.Timing.ScanTimeout)
	defer cancel()
	if r.image == "" {
		image, networks, err := e.serviceTarget(ctx)
		if err != nil {
			return nil, err
		}
		r.image, r.networks = image, networks
	}
	image, networks := r.image, r.networks
	name := e.Service.NamePrefix + r.id + suffix
	r.entry.ServiceContainer = name
	if e.save(r) != nil {
		return nil, errJournal
	}
	spec := ServiceSpec{Name: name, OperationID: r.id, Image: image, Cmd: cmd, Networks: networks, Stdin: stdin,
		Mounts: append(slices.Clone(mounts), e.Service.ExtraMounts...)}
	return e.Engine.RunService(ctx, spec)
}

// stopService stops restic: SIGINT, StopGrace, then SIGKILL (B3). It returns
// the exit code and whether SIGKILL was needed.
func (e *Executor) stopService(svc Service) (int, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	_ = e.Engine.Signal(ctx, svc.ID(), "SIGINT")
	select {
	case code := <-svc.Done():
		return code, false
	case <-e.Clock.After(e.Timing.StopGrace):
	}
	_ = e.Engine.Signal(ctx, svc.ID(), "SIGKILL")
	select {
	case code := <-svc.Done():
		return code, true
	case <-e.Clock.After(30 * time.Second):
		return -1, true
	}
}

func (e *Executor) removeService(id string) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if err := e.Engine.Remove(ctx, id); err != nil {
		e.Log.Warn("service container not removed", "error", short(err))
	}
}

// preflight probes the repository from a service container, stack running:
// "restic snapshots --json --tag fw-stack=<id>,fw-kind=data". Exit codes 10, 11
// and 12 and an unknown parent would otherwise surface only after the stop (B3).
func (e *Executor) preflight(r *run) (agentv1.BackupFailure, string) {
	args := []string{"snapshots", "--json", "--tag", "fw-stack=" + r.p.GetStackId() + ",fw-kind=data"}
	svc, err := e.startService(r, "-probe", args, nil)
	if errors.Is(err, errJournal) {
		return agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL, "journal_write_failed"
	}
	if err != nil {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "service container not started: %s", short(err))
		return agentv1.BackupFailure_BACKUP_FAILURE_SERVICE_CONTAINER, "service_container"
	}
	defer e.removeService(svc.ID())
	var out []byte
	outDone := make(chan struct{})
	go func() {
		defer close(outDone)
		out, _ = io.ReadAll(io.LimitReader(svc.Stdout(), maxProbeOutput))
		_, _ = io.Copy(io.Discard, svc.Stdout())
	}()
	errDone := make(chan struct{})
	go func() {
		defer close(errDone)
		e.readStderr(r, svc.Stderr(), false)
	}()
	code := -1
	timedOut := false
	select {
	case code = <-svc.Done():
	case <-r.ctx.Done():
		code, r.probeKilled = e.stopService(svc)
	case <-e.Clock.After(e.Timing.Preflight):
		timedOut = true
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "the repository did not answer within %s", e.Timing.Preflight)
		code, r.probeKilled = e.stopService(svc)
	}
	if code == ExitKilled {
		r.probeKilled = true
	}
	if r.probeKilled {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "the repository check was killed: a repository lock may be left")
	}
	<-outDone
	<-errDone
	switch {
	case timedOut:
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_UNREACHABLE, "preflight_unreachable"
	case r.ctx.Err() != nil:
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED, "interrupted"
	}
	if f := PreflightFailure(code); f != agentv1.BackupFailure_BACKUP_FAILURE_NONE {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "repository check failed (restic exit %d)", code)
		return f, fmt.Sprintf("preflight exit %d", code)
	}
	if parent := r.p.GetParentSnapshotId(); parent != "" {
		var snaps []struct {
			ID string `json:"id"`
		}
		if err := json.Unmarshal(out, &snaps); err != nil {
			return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED, "preflight output unreadable"
		}
		if !slices.ContainsFunc(snaps, func(s struct {
			ID string `json:"id"`
		}) bool {
			return s.ID == parent
		}) {
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "the parent snapshot %s is not in the repository", parent[:12])
			return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_PARENT, "parent_missing"
		}
	}
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "repository answered")
	return agentv1.BackupFailure_BACKUP_FAILURE_NONE, ""
}

// copy is the second pass, the backup itself, and records its outcome in the journal
// before the restart. It always names its reference: without --parent restic would pick
// the newest snapshot by itself, which is the hot one.
func (e *Executor) copy(r *run) (agentv1.BackupFailure, string) {
	r.entry.State = StateCopying
	_ = e.save(r) // startService saves again and stops on failure
	e.step(r, StepCopy, StepRunning, "")
	args := e.backupArgs(r, "data")
	hot := r.mig != nil && !r.mig.final()
	if r.entry.FullCheck == "" && !hot {
		args = append(args, "--parent", r.p.GetParentSnapshotId())
	} else {
		args = append(args, "--force")
	}
	p, f, detail := e.runBackup(r, "", StepCopy, append(args, DataRoot))
	if f != 0 {
		e.step(r, StepCopy, StepFailed, detail)
		return f, detail
	}
	rec := p.rec
	r.entry.Copy = rec
	r.entry.State = StateStarting
	_ = e.save(r)
	switch {
	case rec.SnapshotID != "":
		// A copy that finished is valid even when a limit fired meanwhile.
		r.mu.Lock()
		r.copyOK = true
		r.mu.Unlock()
		msg := "copy done: snapshot " + rec.SnapshotID[:min(12, len(rec.SnapshotID))]
		if !rec.Complete {
			msg += fmt.Sprintf(", incomplete: %d unreadable files", rec.UnreadableCount)
			r.warnings = append(r.warnings, "copy_incomplete")
		}
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "%s", msg)
		if hot && r.entry.FullCheck == "" {
			r.entry.FullCheck = e.compareWithParent(r, rec.SnapshotID)
		}
		e.step(r, StepCopy, StepDone, "")
		return 0, ""
	case p.interrupted:
		f, d := abortFailure(context.Cause(r.ctx))
		e.step(r, StepCopy, StepFailed, d)
		return f, d
	default:
		d := copyFailedDetail("copy_failed", p)
		e.step(r, StepCopy, StepFailed, d)
		return agentv1.BackupFailure_BACKUP_FAILURE_COPY, d
	}
}

func (e *Executor) readStdout(r *run, rd io.Reader) {
	sc := bufio.NewScanner(rd)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		l := ParseLine(sc.Bytes())
		switch l.Kind {
		case LineStatus:
			e.onStatus(r, l.Status)
		case LineSummary:
			s := l.Summary
			r.mu.Lock()
			r.summary = &s
			r.mu.Unlock()
		}
	}
	_, _ = io.Copy(io.Discard, rd)
}

func (e *Executor) onStatus(r *run, st Status) {
	now := e.Clock.Now()
	r.mu.Lock()
	step := r.progressStep
	mark := [2]uint64{uint64(max(st.BytesDone, 0)), st.FilesDone}
	if mark != r.progressMark {
		r.progressMark = mark
		r.retryingSince = time.Time{} // restic is moving again
	}
	send := r.lastProgress.IsZero() || now.Sub(r.lastProgress) >= e.Timing.ProgressEvery
	if send {
		r.lastProgress = now
	}
	r.mu.Unlock()
	if !send {
		return
	}
	pct := int32(st.PercentDone * 100)
	pct = min(max(pct, 0), 100)
	_ = e.link.Send(&agentv1.Frame{Body: &agentv1.Frame_Progress{Progress: &agentv1.Progress{
		OperationId: r.id, Step: step, Percent: pct, BytesDone: st.BytesDone, TotalBytes: st.TotalBytes,
		FilesDone: st.FilesDone, TotalFiles: st.TotalFiles, SecondsRemaining: st.SecondsRemaining,
	}}})
}

// readStderr turns restic's stderr into log lines; copying=true also collects
// unreadable paths and feeds the unreachable-repository timer.
func (e *Executor) readStderr(r *run, rd io.Reader, copying bool) {
	sc := bufio.NewScanner(rd)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		l := ParseLine(sc.Bytes())
		switch l.Kind {
		case LineError:
			if copying && (l.During == "scan" || l.During == "archival") && l.Item != "" {
				r.mu.Lock()
				r.unreadableN++
				if p, ok := SnapshotPathName(l.Item); ok && len(r.unreadable) < maxUnreadable && !slices.Contains(r.unreadable, clip(p, maxPathText)) {
					p = clip(p, maxPathText)
					r.unreadable = append(r.unreadable, p)
				}
				r.mu.Unlock()
			}
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "restic: %s", l.Message)
		case LineExitError:
			r.mu.Lock()
			r.lastExitErr = clip(l.Message, 120)
			r.mu.Unlock()
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "restic exit %d: %s", l.Code, l.Message)
		case LineRetrying:
			now := e.Clock.Now()
			r.mu.Lock()
			if r.retryingSince.IsZero() {
				r.retryingSince = now
			}
			r.lastRetryAt = now
			logIt := r.lastRetryLog.IsZero() || now.Sub(r.lastRetryLog) >= e.Timing.RetryingLogEvery
			if logIt {
				r.lastRetryLog = now
			}
			r.mu.Unlock()
			if logIt {
				e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "restic: %s", l.Text)
			}
		case LineOther:
			if l.Text != "" {
				e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "restic: %s", l.Text)
			}
		}
	}
	_, _ = io.Copy(io.Discard, rd)
}

// ---------------------------------------------------------------- restart

// restart starts again every container the agent stopped, in order, waiting
// for each dependency's condition before its first start, then waits for the
// stack to be up (B2). Start and health share the stack's health timeout. It
// runs on a context of its own: cancel, the downtime limit and the agent's
// shutdown never cut it.
//
// Until the deadline, transient Docker errors are retried, a container found
// not running is started (at most maxStarts times), and a container whose stop
// request failed is watched for a while, since Docker may still complete that stop.
func (e *Executor) restart(en *Entry) bool {
	opID := en.OperationID
	timeout := time.Duration(en.HealthTimeoutS) * time.Second
	if timeout <= 0 {
		timeout = DefaultHealthTimeout
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout+2*e.Timing.DockerCall)
	defer cancel()
	begin := e.Clock.Now()
	deadline := begin.Add(timeout)
	watchUntil := begin.Add(min(30*time.Second, timeout/4))
	en.State = StateStarting
	e.saveEntry(en)
	e.stepEntry(en, StepStart, StepRunning, "")
	byID := map[string]*JContainer{}
	var order []*JContainer
	for i := range en.Containers {
		c := &en.Containers[i]
		byID[c.ID] = c
		if c.StoppedByAgent {
			order = append(order, c)
		}
	}
	slices.SortStableFunc(order, func(a, b *JContainer) int { return a.Order - b.Order })
	logf := func(level agentv1.LogLevel, format string, a ...any) {
		e.logs.Add(opID, level, fmt.Sprintf(format, a...))
	}
	waited := map[string]bool{}
	starts := map[string]int{}
	gone := map[string]bool{}
	leftAlone := map[string]bool{}
	for {
		pending := 0
		for _, c := range order {
			if gone[c.ID] {
				continue
			}
			if !waited[c.ID] {
				// A dependency whose start failed in this pass is retried first:
				// the dependant waits for the next pass instead of the whole budget.
				blocked := false
				for _, w := range c.Waits {
					dep := byID[w.ID]
					if dep == nil || !dep.WasRunning || gone[w.ID] || starts[w.ID] >= maxStarts {
						continue
					}
					if st, err := e.Engine.Inspect(ctx, w.ID); err != nil || !st.runningNow() {
						blocked = true
					}
				}
				if blocked && e.Clock.Now().Before(deadline) {
					pending++
					continue
				}
				waited[c.ID] = true
				for _, w := range c.Waits {
					dep := byID[w.ID]
					if dep == nil || !dep.WasRunning {
						continue
					}
					if _, ok := e.health.WaitCondition(ctx, w.ID, w.Want, deadline); !ok {
						logf(agentv1.LogLevel_LOG_LEVEL_WARN, "%s: dependency %s not %s; starting it anyway", c.Name, dep.Name, w.Want)
					}
				}
			}
			st, err := e.Engine.Inspect(ctx, c.ID)
			if cerrdefs.IsNotFound(err) {
				gone[c.ID] = true
				logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "%s is gone: cannot start it", c.Name)
				continue
			}
			if err != nil {
				pending++
				continue
			}
			if st.Running {
				if !c.StartedByAgent && !leftAlone[c.ID] {
					leftAlone[c.ID] = true
					logf(agentv1.LogLevel_LOG_LEVEL_INFO, "%s is already running: left alone", c.Name)
				}
				if c.StopFailed && !c.StartedByAgent && e.Clock.Now().Before(watchUntil) {
					pending++ // its stop may still complete
				}
				continue
			}
			if starts[c.ID] >= maxStarts {
				continue // the health wait reports it
			}
			starts[c.ID]++
			logf(agentv1.LogLevel_LOG_LEVEL_INFO, "starting %s", c.Name)
			cctx, ccancel := context.WithTimeout(ctx, e.Timing.DockerCall)
			err = e.Engine.Start(cctx, c.ID)
			ccancel()
			pending++ // check it on the next pass
			if err != nil {
				logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "could not start %s: %s", c.Name, short(err))
				continue
			}
			c.StartedByAgent = true
			e.saveEntry(en)
		}
		if pending == 0 || !e.Clock.Now().Before(deadline) {
			break
		}
		select {
		case <-ctx.Done():
		case <-e.Clock.After(e.Timing.Poll):
		}
		if ctx.Err() != nil {
			break
		}
	}
	en.StartedAt = e.Clock.Now()
	en.State = StateHealth
	e.saveEntry(en)
	notStarted := 0
	for _, c := range order {
		if gone[c.ID] || (!c.StartedByAgent && !leftAlone[c.ID]) {
			notStarted++
		}
	}
	if notStarted > 0 {
		e.stepEntry(en, StepStart, StepFailed, fmt.Sprintf("%d containers not started", notStarted))
	} else {
		e.stepEntry(en, StepStart, StepDone, "")
	}

	e.stepEntry(en, StepHealth, StepRunning, "")
	var ids []string
	for _, c := range en.Containers {
		if c.WasRunning {
			ids = append(ids, c.ID)
		}
	}
	last, up, upAt := e.health.WaitUpAt(ctx, ids, deadline)
	for _, id := range ids {
		if st := last[id]; !st.instantUp() {
			logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "%s is not up: status %s, health %q, restarts %d",
				byID[id].Name, st.Status, st.Health, st.RestartCount)
		}
	}
	en.lastHealth = last
	if up {
		en.UpAt = upAt
		en.HealthyAt = e.Clock.Now()
		e.stepEntry(en, StepHealth, StepDone, "")
	} else {
		e.stepEntry(en, StepHealth, StepFailed, "restart_unhealthy")
	}
	e.saveEntry(en)
	return up
}

func (e *Executor) saveEntry(en *Entry) {
	if err := e.Journal.Save(en); err != nil {
		e.Log.Error("journal write failed", "operation_id", en.OperationID, "error", err.Error())
	}
}

// resultOf builds the BackupResult from the journal entry.
func (e *Executor) resultOf(en *Entry) *agentv1.BackupResult {
	br := &agentv1.BackupResult{ResticExitCode: -1, Steps: stepsProto(en)}
	ms := func(t time.Time) int64 {
		if t.IsZero() {
			return 0
		}
		return t.UnixMilli()
	}
	// Touched as soon as one stop request may have been sent: the flag is
	// journaled before the request, and a request that errored may still
	// complete inside Docker.
	br.StackTouched = slices.ContainsFunc(en.Containers, func(c JContainer) bool { return c.StoppedByAgent })
	br.StoppedAtUnixMs, br.StartedAtUnixMs, br.HealthyAtUnixMs = ms(en.StoppedAt), ms(en.StartedAt), ms(en.HealthyAt)
	if !en.StoppedAt.IsZero() {
		// Downtime ends when the stack was up, not when the stability window
		// confirmed it; without a healthy stack, at the end of the starts.
		end := en.UpAt
		if end.IsZero() {
			end = en.HealthyAt
		}
		if end.IsZero() {
			end = en.StartedAt
		}
		if !end.IsZero() {
			br.DowntimeMs = end.Sub(en.StoppedAt).Milliseconds()
		}
	}
	if c := en.Copy; c != nil {
		br.SnapshotId, br.Complete, br.ResticExitCode = c.SnapshotID, c.Complete, int32(c.ExitCode)
		br.Summary = c.Summary.Proto()
		br.Unreadable, br.UnreadableCount, br.StaleLockPossible = c.Unreadable, c.UnreadableCount, c.StaleLockPossible
	}
	hotOf(en, br)
	for _, c := range en.Containers {
		st, ok := en.lastHealth[c.ID]
		cs := &agentv1.BackupContainerState{Name: c.Name, WasRunning: c.WasRunning, StartedByAgent: c.StartedByAgent}
		if ok {
			cs.Status, cs.Health, cs.RestartCount = st.Status, st.Health, uint32(max(st.RestartCount, 0))
			cs.LastHealthOutput, cs.Up = clip(st.LastHealthOutput, MaxHealthOutput), st.instantUp()
		}
		br.Containers = append(br.Containers, cs)
	}
	return br
}

// hotOf adds what the first pass did.
func hotOf(en *Entry, br *agentv1.BackupResult) {
	if en.Hot != nil {
		br.HotSnapshotId, br.HotSummary = en.Hot.SnapshotID, en.Hot.Summary.Proto()
	}
	br.FullCheckReason = en.FullCheck
}

func stepDone(en *Entry, name string) bool {
	return slices.ContainsFunc(en.Steps, func(s StepRecord) bool { return s.Step == name && s.State == StepDone })
}

// finish journals the result, then sends it (resent until BackupResultAck).
func (e *Executor) finish(r *run, outcome agentv1.OperationOutcome, detail string, br *agentv1.BackupResult, journaled bool) {
	res := &agentv1.OperationResult{OperationId: r.id, Outcome: outcome, Detail: clip(detail, maxDetail),
		TypedResult: &agentv1.OperationResult_Backup{Backup: br}}
	if r.mig != nil {
		res.Outcome, res.TypedResult = r.mig.result(outcome, br)
	}
	r.entry.State = StateFinished
	r.entry.Outcome = outcome.String()
	r.entry.Failure = br.GetFailure().String()
	r.entry.Detail = res.Detail
	if journaled {
		if err := r.entry.SetResult(res); err != nil {
			e.Log.Error("result not encodable: not journaled", "operation_id", r.id, "error", err.Error())
		} else {
			_ = e.save(r)
		}
	}
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "finished: %s (%s)", strings.TrimPrefix(outcome.String(), "OPERATION_OUTCOME_"),
		strings.TrimPrefix(br.GetFailure().String(), "BACKUP_FAILURE_"))
	e.logs.Flush()
	e.Log.Info("backup finished", "operation_id", r.id, "outcome", outcome.String(), "failure", br.GetFailure().String())
	e.mu.Lock()
	e.results[r.id] = res
	if e.current == r {
		e.current = nil
		e.Slot.Release(r.id)
	}
	e.mu.Unlock()
	_ = e.link.Send(&agentv1.Frame{Body: &agentv1.Frame_OperationResult{OperationResult: res}})
}

// ---------------------------------------------------------------- connection

// Connected is called after Welcome (and after Resync was sent): logs are
// resent from the central's acknowledged sequence and unacknowledged results again.
func (e *Executor) Connected(send Sender, logAcks map[string]uint64) {
	e.init()
	e.link.Set(send)
	e.logs.Connected(logAcks)
	e.logs.Flush()
	e.mu.Lock()
	var res []*agentv1.OperationResult
	for _, id := range sortedKeys(e.results) {
		res = append(res, e.results[id])
	}
	e.mu.Unlock()
	for _, r := range res {
		_ = e.link.Send(&agentv1.Frame{Body: &agentv1.Frame_OperationResult{OperationResult: r}})
	}
}

// Disconnected is called when the connection closes.
func (e *Executor) Disconnected() { e.link.Set(nil) }

// ResyncEntries lists the journal entries the central has not acknowledged.
func (e *Executor) ResyncEntries() []*agentv1.JournalEntry {
	e.init()
	entries, _, err := e.Journal.List()
	if err != nil {
		e.Log.Warn("journal not readable for resync", "error", err.Error())
	}
	var out []*agentv1.JournalEntry
	seen := map[string]bool{}
	withResult := 0
	slices.Reverse(entries) // newest first
	for _, en := range entries {
		if en.Reported || !en.IsBackup() {
			continue
		}
		seen[en.OperationID] = true
		je := &agentv1.JournalEntry{OperationId: en.OperationID, Type: en.Kind, State: "running"}
		if en.Finished() {
			je.State = "finished"
			if r, err := en.LoadResult(); err == nil && r != nil {
				je.Outcome, je.Detail = r.GetOutcome(), r.GetDetail()
				// The full result travels for the most recent entries only, to keep
				// the frame small; every result is also resent as OperationResult.
				if withResult < maxResyncResults {
					je.Backup = r.GetBackup()
					if en.Kind == TypeMigrationCopy { // phase 2 results travel as restore_result (P26)
						je.RestoreResult = r
					}
					withResult++
				}
			}
		}
		out = append(out, je)
	}
	e.mu.Lock()
	for _, id := range sortedKeys(e.results) {
		if !seen[id] { // journal write failed: kept in memory only
			r := e.results[id]
			je := &agentv1.JournalEntry{OperationId: id, Type: TypeBackup, State: "finished",
				Outcome: r.GetOutcome(), Detail: r.GetDetail(), Backup: r.GetBackup()}
			if r.GetMigrationCopy() != nil {
				je.Type, je.RestoreResult = TypeMigrationCopy, r
			}
			out = append(out, je)
		}
	}
	e.mu.Unlock()
	return out
}

// AckResult marks the entry reported once the central stored the result.
func (e *Executor) AckResult(id string) {
	e.init()
	e.mu.Lock()
	_, known := e.results[id]
	delete(e.results, id)
	e.mu.Unlock()
	// The channel gives every acknowledgement to this executor and to the restore's: each marks
	// its own entries only.
	if en, err := e.Journal.Load(id); err == nil && en.IsBackup() && en.Finished() && !en.Reported {
		en.Reported = true
		e.saveEntry(en)
	} else if !known {
		return
	}
	if e.logs.Done(id) {
		e.logs.Forget(id)
	}
	// Retention holds on a long-running agent too, not only from one start to the next.
	if err := e.Journal.Prune(); err != nil {
		e.Log.Warn("journal prune failed", "error", err.Error())
	}
}

// AckLogs records a LogAck. Once the result is acknowledged as well, the
// operation leaves the log book (its last LogAck may come after the result's).
func (e *Executor) AckLogs(id string, seq uint64) {
	e.init()
	e.logs.Ack(id, seq)
	e.mu.Lock()
	inFlight := e.results[id] != nil || (e.current != nil && e.current.id == id) || e.pendingID == id
	e.mu.Unlock()
	if !inFlight && e.logs.Done(id) {
		e.logs.Forget(id)
	}
}

// ---------------------------------------------------------------- recovery

// Recover runs at agent start, before the channel opens (design "Journal"):
// stale temp files are already gone (OpenJournal); for each unfinished entry
// its service container is stopped and removed, the stack restarted and the
// outcome set to failed (interrupted); other leftover service containers of
// this agent are removed; finished, unreported results are queued for resend.
func (e *Executor) Recover(ctx context.Context) error {
	e.init()
	entries, bad, err := e.Journal.List()
	if err != nil {
		return fmt.Errorf("read journal: %w", err)
	}
	for _, b := range bad {
		e.Log.Error("journal entry unreadable; kept for inspection", "file", b)
	}
	for _, en := range entries {
		if en.Reported || !en.IsBackup() {
			continue
		}
		e.logs.Open(en.OperationID)
		if en.Finished() {
			if r, err := en.LoadResult(); err == nil && r != nil {
				e.mu.Lock()
				e.results[en.OperationID] = r
				e.mu.Unlock()
			}
			continue
		}
		e.recoverEntry(ctx, en)
	}
	if refs, err := e.Engine.ListServices(ctx, e.Service.NamePrefix); err == nil {
		for _, ref := range refs {
			e.Log.Warn("removing a leftover service container", "name", ref.Name)
			if ref.Running {
				_, _ = e.stopByID(ref.ID)
			}
			e.removeService(ref.ID)
		}
	} else {
		e.Log.Warn("cannot list leftover service containers", "error", short(err))
	}
	if err := e.Journal.Prune(); err != nil {
		e.Log.Warn("journal prune failed", "error", err.Error())
	}
	return nil
}

// stopByID stops a leftover service container (SIGINT, StopGrace, SIGKILL) and
// returns its exit code (-1 if unknown) and whether SIGKILL was needed.
func (e *Executor) stopByID(id string) (int, bool) {
	ctx, cancel := context.WithTimeout(context.Background(), e.Timing.StopGrace+30*time.Second)
	defer cancel()
	_ = e.Engine.Signal(ctx, id, "SIGINT")
	wctx, wcancel := context.WithTimeout(ctx, e.Timing.StopGrace)
	code, err := e.Engine.WaitExit(wctx, id)
	wcancel()
	if err == nil {
		return code, false
	}
	_ = e.Engine.Signal(ctx, id, "SIGKILL")
	code, err = e.Engine.WaitExit(ctx, id)
	if err != nil {
		code = -1
	}
	return code, true
}

func (e *Executor) recoverEntry(ctx context.Context, en *Entry) {
	id := en.OperationID
	e.Log.Warn("the agent restarted during a backup: recovering", "operation_id", id, "state", en.State)
	e.logs.Add(id, agentv1.LogLevel_LOG_LEVEL_WARN, "the agent restarted during this operation (state "+en.State+"): recovering")
	killed, exit, found := false, -1, false
	if en.ServiceContainer != "" {
		if refs, err := e.Engine.ListServices(ctx, en.ServiceContainer); err == nil {
			for _, ref := range refs {
				if ref.Name != en.ServiceContainer {
					continue
				}
				found = true
				if ref.Running {
					e.logs.Add(id, agentv1.LogLevel_LOG_LEVEL_WARN, "stopping the orphan service container")
					exit, killed = e.stopByID(ref.ID)
				} else {
					// Its output is gone (log driver "none"), but the exit code is
					// kept: a wait on a stopped container returns it at once.
					wctx, wcancel := context.WithTimeout(ctx, 30*time.Second)
					if c, err := e.Engine.WaitExit(wctx, ref.ID); err == nil {
						exit = c
					}
					wcancel()
				}
				e.removeService(ref.ID)
			}
		}
	}
	var warnings []string
	// Only the backup's own container has no suffix: the others (probe, first pass and its
	// comparison) never write a copy.
	if en.Copy == nil && found && strings.HasSuffix(en.ServiceContainer, id) {
		// restic ended while the agent was down: its summary is lost. On exit 0
		// or 3 a snapshot tagged fw-op=<id> exists; the central completes the
		// copy from it (design "orphan scan").
		en.Copy = &CopyRecord{ExitCode: exit, StaleLockPossible: killed || exit == ExitKilled}
		if ok, _ := CopyOutcome(exit); ok && !killed {
			warnings = append(warnings, "copy_outcome_unknown")
			e.logs.Add(id, agentv1.LogLevel_LOG_LEVEL_WARN,
				fmt.Sprintf("restic ended with exit %d while the agent was down: the snapshot id is not known here", exit))
		}
	}
	healthy := true
	// A migration copy never stopped anything: nothing to start (the hold keeps a FINAL stack down).
	if en.State != StatePreparing && en.Kind != TypeMigrationCopy {
		healthy = e.restart(en)
	}
	if en.Copy == nil && killed {
		en.Copy = &CopyRecord{ExitCode: exit, StaleLockPossible: true}
	}
	br := e.resultOf(en)
	br.Failure = agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED
	br.Warnings = warnings
	if !healthy {
		br.Warnings = append(br.Warnings, "restart_unhealthy")
	}
	res := &agentv1.OperationResult{OperationId: id, Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED,
		Detail: "interrupted: the agent restarted during the operation", TypedResult: &agentv1.OperationResult_Backup{Backup: br}}
	if en.Kind == TypeMigrationCopy {
		res.TypedResult = &agentv1.OperationResult_MigrationCopy{MigrationCopy: &agentv1.MigrationCopyResult{
			Failure: agentv1.MigrationFailure_MIGRATION_FAILURE_COPY, Copy: br}}
	}
	en.State, en.Outcome, en.Failure, en.Detail = StateFinished, res.Outcome.String(), br.Failure.String(), res.Detail
	if err := en.SetResult(res); err != nil {
		e.Log.Error("result not encodable: not journaled", "operation_id", id, "error", err.Error())
	} else {
		e.saveEntry(en)
	}
	e.logs.Add(id, agentv1.LogLevel_LOG_LEVEL_INFO, "finished: FAILED (INTERRUPTED)")
	e.logs.Flush()
	e.mu.Lock()
	e.results[id] = res
	e.mu.Unlock()
}

// short is the first line of an error, bounded.
func short(err error) string {
	if err == nil {
		return ""
	}
	s := err.Error()
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		s = s[:i]
	}
	return clip(s, maxDetail)
}
