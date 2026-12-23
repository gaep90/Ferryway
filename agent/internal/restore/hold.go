package restore

import (
	"context"
	"encoding/json"
	"slices"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Stack holds (docs/dev/stage10-central-design.md, "New agent operations"). A stack.stop
// leaves the stack stopped and held: the hold is the stop operation's journal entry (kind
// stack.stop, id = the operation id), written before the first change, and it lists every
// container with whether it was running, whether the agent stopped it, and its previous
// restart policy. stack.start releases it. A hold of purpose restore_in_place follows the
// guaranteed-restart rule: the agent starts the stack by itself after hold_idle_timeout_s
// with no long operation running, and at once when the agent starts. A relocate hold never
// restarts by itself (a stack never runs on two nodes): its containers keep policy "no". A
// relocate stop of a stack that runs again under such a hold stops it again, and a stop with
// keep_stopped (the stack already lives on another node) is never undone (restop.go).

const (
	holdStopping = "stopping"
	holdHeld     = "held"
	holdStarting = "starting"
	holdReleased = "released"

	purposeInPlace  = "restore_in_place"
	purposeRelocate = "relocate"

	releasedByStart      = "start"
	releasedByIdle       = "idle_timeout"
	releasedByAgentStart = "agent_start"
	releasedByPruned     = "pruned"
	releasedByStopFailed = "stop_failed"

	defaultHoldIdle = time.Hour
	maxHoldIdle     = 24 * time.Hour
	defaultHoldTick = 30 * time.Second
	holdPruneEvery  = 24 * time.Hour
	// holdReportFor: a hold released by the agent is reported in every Resync this long
	// (there is no acknowledgement of a StackHoldState; the central ignores repeats).
	holdReportFor = 24 * time.Hour
	// journalHeld is the entry state while the hold is active: the stage 6 prune removes
	// only "finished" entries.
	journalHeld = "held"
)

type holdWait struct {
	Name string `json:"name"`
	Cond string `json:"cond"`
}

type holdContainer struct {
	ID             string     `json:"id"`
	Name           string     `json:"name"`
	WasRunning     bool       `json:"was_running"`
	StoppedByAgent bool       `json:"stopped_by_agent"` // written before the stop request
	StartedByAgent bool       `json:"started_by_agent"`
	Policy         string     `json:"policy"` // restart policy before the hold
	MaxRetries     uint32     `json:"max_retries"`
	PolicySet      bool       `json:"policy_set"` // set to "no" by the hold (written before the change)
	Order          int        `json:"order"`      // start order, -1 when not running before
	Waits          []holdWait `json:"waits,omitempty"`
	Service        string     `json:"service,omitempty"`
	OneOff         bool       `json:"oneoff,omitempty"`
}

type holdRecord struct {
	Purpose        string          `json:"purpose"`
	State          string          `json:"state"`
	KeepStopped    bool            `json:"keep_stopped,omitempty"` // a stop that fails or is interrupted stays held
	IdleTimeoutS   uint32          `json:"idle_timeout_s"`
	HeldAt         time.Time       `json:"held_at"`
	StoppedAt      time.Time       `json:"stopped_at"`
	ReleasedBy     string          `json:"released_by,omitempty"`
	ReleasedAt     time.Time       `json:"released_at"`
	Healthy        bool            `json:"healthy"`
	Running        []string        `json:"running,omitempty"` // relocate: found running (started by hand)
	Containers     []holdContainer `json:"containers"`
	Volumes        []string        `json:"volumes,omitempty"` // named volumes they mount (stack.remove)
	HealthTimeoutS uint32          `json:"health_timeout_s,omitempty"`
	// PolicyNo: the stop was asked to set every restart policy to "no" (finishRelocateStop).
	PolicyNo bool `json:"policy_no,omitempty"`
	// Undo: the start under way (State "starting") undoes a stop that did not end; it is not a
	// stack.start of the central.
	Undo bool `json:"undo,omitempty"`
}

func holdOf(en *backup.Entry) *holdRecord {
	if en == nil || len(en.Hold) == 0 {
		return nil
	}
	h := &holdRecord{}
	if json.Unmarshal(en.Hold, h) != nil {
		return nil
	}
	return h
}

// leftStopping reports a keep_stopped stop that did not reach the write of "held": it counts as
// held, never as a stop to undo.
func (h *holdRecord) leftStopping() bool { return h.State == holdStopping && h.KeepStopped }

func purposeName(p agentv1.StackHoldPurpose) string {
	if p == agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE {
		return purposeRelocate
	}
	return purposeInPlace
}

func purposeProto(p string) agentv1.StackHoldPurpose {
	if p == purposeRelocate {
		return agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE
	}
	return agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE
}

// needsReport: active holds are always in the Resync; a released one for holdReportFor.
func (h *holdRecord) needsReport(now time.Time) bool {
	return h.State != holdReleased || now.Sub(h.ReleasedAt) < holdReportFor
}

func (h *holdRecord) state(en *backup.Entry) *agentv1.StackHoldState {
	st := &agentv1.StackHoldState{HoldOperationId: en.OperationID, StackKey: en.StackKey,
		Purpose: purposeProto(h.Purpose), State: h.State, ReleasedBy: h.ReleasedBy, Healthy: h.Healthy,
		Running: slices.Clone(h.Running)}
	if !h.ReleasedAt.IsZero() {
		st.ReleasedAtUnixMs = h.ReleasedAt.UnixMilli()
	}
	return st
}

func (h *holdRecord) policies() []*agentv1.RestoreContainerPolicy {
	var out []*agentv1.RestoreContainerPolicy
	for _, c := range h.Containers {
		out = append(out, &agentv1.RestoreContainerPolicy{Container: c.Name, Name: c.Policy, MaxRetries: c.MaxRetries})
	}
	return out
}

// ---------------------------------------------------------------- storage

// saveHold writes the hold into its entry (the journal, or memory without one). Callers
// hold holdMu.
func (e *Executor) saveHoldLocked(en *backup.Entry, h *holdRecord) error {
	b, err := json.Marshal(h)
	if err != nil {
		return err
	}
	en.Hold = b
	switch {
	case h.State == holdReleased && en.Result != nil:
		en.State = journalFinished
	case h.State != holdReleased:
		en.State = journalHeld
	}
	if e.Journal == nil {
		if e.memHolds == nil {
			e.memHolds = map[string]*backup.Entry{}
		}
		e.memHolds[en.OperationID] = en
		return nil
	}
	if !e.Journal.Has(en.OperationID) {
		return e.Journal.Create(en)
	}
	return e.Journal.Save(en)
}

func (e *Executor) saveHold(en *backup.Entry, h *holdRecord) error {
	e.holdMu.Lock()
	defer e.holdMu.Unlock()
	return e.saveHoldLocked(en, h)
}

// holdEntries returns the stack.stop entries that carry a hold.
func (e *Executor) holdEntries() []*backup.Entry {
	e.holdMu.Lock()
	defer e.holdMu.Unlock()
	var out []*backup.Entry
	if e.Journal == nil {
		for _, en := range e.memHolds {
			out = append(out, en)
		}
		slices.SortFunc(out, func(a, b *backup.Entry) int { return a.CreatedAt.Compare(b.CreatedAt) })
		return out
	}
	entries, _, err := e.Journal.List()
	if err != nil {
		e.log().Warn("journal not readable", "error", err.Error())
		return nil
	}
	for _, en := range entries {
		if en.Kind == TypeStackStop && len(en.Hold) > 0 {
			out = append(out, en)
		}
	}
	return out
}

func (e *Executor) loadHold(id string) (*backup.Entry, *holdRecord) {
	e.holdMu.Lock()
	defer e.holdMu.Unlock()
	var en *backup.Entry
	if e.Journal == nil {
		en = e.memHolds[id]
	} else if l, err := e.Journal.Load(id); err == nil {
		en = l
	}
	if en == nil || en.Kind != TypeStackStop {
		return nil, nil
	}
	h := holdOf(en)
	if h == nil {
		return nil, nil
	}
	return en, h
}

// activeHold returns the active hold of a stack, if any.
func (e *Executor) activeHold(stackKey string) (*backup.Entry, *holdRecord) {
	for _, en := range e.holdEntries() {
		if en.StackKey != stackKey {
			continue
		}
		if h := holdOf(en); h != nil && h.State != holdReleased {
			return en, h
		}
	}
	return nil, nil
}

// Held reports whether the stack is held stopped (a backup of it is refused: it would
// start the stack again).
func (e *Executor) Held(stackKey string) bool {
	en, _ := e.activeHold(stackKey)
	return en != nil
}

// memHoldStates are the holds to report when there is no journal.
func (e *Executor) memHoldStates() []*agentv1.StackHoldState {
	if e.Journal != nil {
		return nil
	}
	var out []*agentv1.StackHoldState
	for _, en := range e.holdEntries() {
		if h := holdOf(en); h != nil && h.needsReport(e.now()) {
			out = append(out, h.state(en))
		}
	}
	return out
}

// ---------------------------------------------------------------- release

// releaseOutcome is what a release did.
type releaseOutcome struct {
	started, alreadyRunning, missing []string
	policiesRestored                 bool
	healthy                          bool
	healthyAt                        time.Time
	states                           []*agentv1.RestoreContainerState
}

// releaseHold puts back the restart policies (when asked: the hold's record, else the
// fallback given), starts the containers the hold stopped in their start order with the
// dependency waits, waits until every container that was running is up (stage 6 health
// rule), then marks the hold released. ctx should not end on a cancel: a start always goes
// on to the end (guaranteed restart).
func (e *Executor) releaseHold(ctx context.Context, en *backup.Entry, h *holdRecord, by string, restorePolicies bool,
	fallback []*agentv1.RestoreContainerPolicy, health time.Duration, logf func(string, ...any)) releaseOutcome {
	var out releaseOutcome
	h.Undo = by != releasedByStart && (h.State == holdStopping || h.Undo)
	h.State = holdStarting
	if err := e.saveHold(en, h); err != nil {
		e.log().Warn("hold not written", "operation_id", en.OperationID, "error", err.Error())
	}
	if restorePolicies {
		out.policiesRestored = e.putBackPolicies(ctx, h, fallback, logf)
	}
	order := make([]*holdContainer, 0, len(h.Containers))
	for i := range h.Containers {
		if h.Containers[i].StoppedByAgent {
			order = append(order, &h.Containers[i])
		}
	}
	slices.SortStableFunc(order, func(a, b *holdContainer) int { return a.Order - b.Order })
	for _, c := range order {
		for _, w := range c.Waits {
			if err := e.waitOne(ctx, w.Name, w.Cond, health); err != nil && logf != nil {
				logf("%s: dependency %s not ready; starting it anyway", c.Name, w.Name)
			}
		}
		insp, err := e.API.ContainerInspect(ctx, c.ID, client.ContainerInspectOptions{})
		if cerrdefs.IsNotFound(err) {
			out.missing = append(out.missing, c.Name)
			continue
		}
		if err == nil && insp.Container.State != nil && insp.Container.State.Running {
			out.alreadyRunning = append(out.alreadyRunning, c.Name)
			continue
		}
		if logf != nil {
			logf("starting %s", c.Name)
		}
		if _, err := e.API.ContainerStart(ctx, c.ID, client.ContainerStartOptions{}); err != nil {
			if logf != nil {
				logf("could not start %s: %s", c.Name, bound(err.Error()))
			}
			continue
		}
		c.StartedByAgent = true
		out.started = append(out.started, c.Name)
		_ = e.saveHold(en, h)
	}
	var names []string
	for _, c := range h.Containers {
		if c.WasRunning && !slices.Contains(out.missing, c.Name) {
			names = append(names, c.Name)
		}
	}
	out.states, out.healthy, out.healthyAt = e.waitHealthy(ctx, names, health, nil)
	h.State, h.ReleasedBy, h.ReleasedAt, h.Healthy = holdReleased, by, e.now(), out.healthy
	if err := e.saveHold(en, h); err != nil {
		e.log().Warn("hold not written", "operation_id", en.OperationID, "error", err.Error())
	}
	return out
}

// putBackPolicies restores the policies the hold set to "no" (the fallback list when the
// record has none); a container that is gone is skipped.
func (e *Executor) putBackPolicies(ctx context.Context, h *holdRecord, fallback []*agentv1.RestoreContainerPolicy,
	logf func(string, ...any)) bool {
	type target struct {
		ref, name, policy string
		max               uint32
	}
	var targets []target
	for _, c := range h.Containers {
		if c.PolicySet {
			targets = append(targets, target{c.ID, c.Name, c.Policy, c.MaxRetries})
		}
	}
	if len(targets) == 0 {
		for _, p := range fallback {
			targets = append(targets, target{p.GetContainer(), p.GetContainer(), p.GetName(), p.GetMaxRetries()})
		}
	}
	ok := len(targets) > 0
	for _, t := range targets {
		if t.policy == "" {
			t.policy = "no"
		}
		want := container.RestartPolicy{Name: container.RestartPolicyMode(t.policy), MaximumRetryCount: int(t.max)}
		if _, err := e.API.ContainerUpdate(ctx, t.ref, client.ContainerUpdateOptions{RestartPolicy: &want}); err != nil {
			if !cerrdefs.IsNotFound(err) {
				ok = false
				if logf != nil {
					logf("could not put back the restart policy of %s", t.name)
				}
			}
		}
	}
	return ok
}

// ---------------------------------------------------------------- idle timeout, pruning, recovery

// RunHolds checks the holds every HoldTick until ctx ends: an in-place hold idle for its
// timeout (no long operation running) is released, a relocate stop cut by a restart that could
// not be finished at the start is tried again, and once a day relocate holds whose containers
// are all gone are pruned.
func (e *Executor) RunHolds(ctx context.Context) {
	tick := e.HoldTick
	if tick <= 0 {
		tick = defaultHoldTick
	}
	t := time.NewTicker(tick)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			e.TickHolds(ctx)
		}
	}
}

// TickHolds is one round of RunHolds.
func (e *Executor) TickHolds(ctx context.Context) {
	now := e.now()
	e.holdMu.Lock()
	busy := e.Slot.Holder() != "" || e.Running() != ""
	if busy {
		e.lastBusy = now
	}
	lastBusy := e.lastBusy
	unfinished := slices.Clone(e.unfinished)
	prune := now.Sub(e.lastPrune) >= holdPruneEvery
	if prune {
		e.lastPrune = now
	}
	e.holdMu.Unlock()
	if busy {
		return
	}
	for _, id := range unfinished {
		e.retryRelocateStop(ctx, id)
	}
	for _, en := range e.holdEntries() {
		h := holdOf(en)
		if h == nil || h.State != holdHeld {
			continue
		}
		if h.Purpose == purposeRelocate {
			// With the slot, on a fresh read: a stack.stop or stack.start may have changed the
			// hold since the list was read, and must not run while it is written here.
			if slotID := "hold-prune:" + en.OperationID; prune && e.Slot.Acquire(slotID) {
				if cur, ch := e.loadHold(en.OperationID); cur != nil && ch.State == holdHeld {
					e.pruneRelocate(ctx, cur, ch)
				}
				e.Slot.Release(slotID)
			}
			continue
		}
		idle := time.Duration(h.IdleTimeoutS) * time.Second
		if idle <= 0 {
			idle = defaultHoldIdle
		}
		ref := h.HeldAt
		if lastBusy.After(ref) {
			ref = lastBusy
		}
		if now.Sub(ref) < idle {
			continue
		}
		slotID := "hold-release:" + en.OperationID
		if !e.Slot.Acquire(slotID) {
			continue
		}
		e.log().Warn("hold idle for its timeout: starting the stack again", "operation_id", en.OperationID, "stack", en.StackKey)
		e.holdLog(en.OperationID, "the hold was idle for its timeout: the stack is started again")
		out := e.releaseHold(context.WithoutCancel(ctx), en, h, releasedByIdle, true, nil, e.holdHealth(h), nil)
		e.holdLog(en.OperationID, "hold released (idle timeout), healthy: %t", out.healthy)
		e.Slot.Release(slotID)
	}
}

func (e *Executor) holdHealth(h *holdRecord) time.Duration {
	return bounded(h.HealthTimeoutS, defaultHealth, maxHealth)
}

// holdLog adds a line to the log of the stop operation that created the hold.
func (e *Executor) holdLog(id, format string, a ...any) {
	if e.Logs == nil {
		return
	}
	e.Logs.Open(id)
	r := &run{id: id, e: e}
	r.logf(agentv1.LogLevel_LOG_LEVEL_WARN, format, a...)
}

// pruneRelocate releases a relocate hold whose containers are all gone (removed by hand
// or in Portainer); it also records containers found running (started by hand).
func (e *Executor) pruneRelocate(ctx context.Context, en *backup.Entry, h *holdRecord) {
	gone := 0
	var running []string
	for _, c := range h.Containers {
		insp, err := e.API.ContainerInspect(ctx, c.ID, client.ContainerInspectOptions{})
		if cerrdefs.IsNotFound(err) {
			gone++
			continue
		}
		if err == nil && insp.Container.State != nil && insp.Container.State.Running {
			running = append(running, c.Name)
		}
	}
	slices.Sort(running)
	if gone == len(h.Containers) {
		h.State, h.ReleasedBy, h.ReleasedAt = holdReleased, releasedByPruned, e.now()
		e.log().Info("relocate hold pruned: its containers are gone", "operation_id", en.OperationID)
	} else if slices.Equal(running, h.Running) {
		return
	}
	h.Running = running
	if err := e.saveHold(en, h); err != nil {
		e.log().Warn("hold not written", "operation_id", en.OperationID, "error", err.Error())
	}
}

// recoverHolds runs at agent start (before the channel opens): an in-place stop the agent did
// not finish is undone (what was stopped is started again, the policies put back) and fails; a
// stop with keep_stopped fails too, but starts nothing and stays held;
// an in-place hold is released at once (guaranteed restart); a start the agent did not
// finish is completed; a relocate hold stays, its containers checked. A relocate stop the
// agent did not finish, or was undoing (a node going down first refuses the Engine calls of
// the stop), is finished, never undone: the stack may run on the other node, so an agent or
// node restart never starts it here (docs/dev/phase2-agent-design.md, "Open points closed").
func (e *Executor) recoverHolds(ctx context.Context) {
	for _, en := range e.holdEntries() {
		h := holdOf(en)
		if h == nil || h.State == holdReleased {
			continue
		}
		health := e.holdHealth(h)
		switch {
		case h.leftStopping(): // before cutRelocateStop, which it also is: it ends failed
			e.log().Warn("the agent restarted while it stopped a stack that lives on another node: nothing is started", "operation_id", en.OperationID)
			e.holdLog(en.OperationID, "the agent restarted while the stack was being stopped: it stays held, nothing is started")
			h.State, h.HeldAt = holdHeld, e.now()
			if err := e.saveHold(en, h); err != nil {
				e.log().Warn("hold not written", "operation_id", en.OperationID, "error", err.Error())
			}
			if en.Result == nil {
				e.journalFinish(TypeStackStop, &agentv1.OperationResult{OperationId: en.OperationID,
					Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, Detail: "stop: " + interruptedDetail,
					TypedResult: &agentv1.OperationResult_StackStop{StackStop: interruptedStop(en, h)}})
			}
		case h.cutRelocateStop(en):
			e.holdLog(en.OperationID, "the agent restarted while the stack was being stopped: the stop is finished, nothing is started")
			if e.finishRelocateStop(ctx, en, h) {
				e.finishHeldStop(en)
			} else {
				e.holdMu.Lock()
				e.unfinished = append(e.unfinished, en.OperationID) // TickHolds tries again
				e.holdMu.Unlock()
			}
		case h.Purpose == purposeRelocate && (h.State == holdStopping || h.State == holdStarting && h.Undo):
			// The stop ended (its result is written) and was undone; only the last write of the
			// hold is missing. Nothing is started now: the stack may run on the other node.
			h.State, h.ReleasedBy, h.ReleasedAt = holdReleased, releasedByStopFailed, e.now()
			if err := e.saveHold(en, h); err != nil {
				e.log().Warn("hold not written", "operation_id", en.OperationID, "error", err.Error())
			}
		case h.State == holdStopping || h.State == holdStarting && h.Undo:
			e.log().Warn("the agent restarted during a stack stop: starting it again", "operation_id", en.OperationID)
			e.holdLog(en.OperationID, "the agent restarted while the stack was being stopped: it is started again")
			e.releaseHold(ctx, en, h, releasedByAgentStart, true, nil, health, nil)
			if en.Result == nil {
				e.failCutStop(en.OperationID)
			}
		case h.State == holdStarting || h.Purpose == purposeInPlace:
			e.log().Warn("the agent started with a stack held: starting it again", "operation_id", en.OperationID)
			e.holdLog(en.OperationID, "the agent started with the stack held: it is started again (guaranteed restart)")
			e.releaseHold(ctx, en, h, releasedByAgentStart, true, nil, health, nil)
			e.finishHeldStop(en)
		default:
			e.finishHeldStop(en)
			// Read again: the line above may have added the result, which a save of en would drop.
			if cur, ch := e.loadHold(en.OperationID); cur != nil {
				e.pruneRelocate(ctx, cur, ch)
			}
		}
	}
}

// cutRelocateStop reports a relocate stop, or its undo, that an agent or node restart cut: it has
// no result yet. (A stop under way in this process looks the same: only recoverHolds asks, and
// TickHolds for the stops recoverHolds found.)
func (h *holdRecord) cutRelocateStop(en *backup.Entry) bool {
	return h.Purpose == purposeRelocate && en.Result == nil && (h.State == holdStopping || h.State == holdStarting && h.Undo)
}

// retryRelocateStop is finishRelocateStop later than the agent start: with the node's slot, on
// the hold as it is now, and with the result sent to the central.
func (e *Executor) retryRelocateStop(ctx context.Context, id string) {
	slotID := "hold-finish:" + id
	if !e.Slot.Acquire(slotID) {
		return
	}
	defer e.Slot.Release(slotID)
	en, h := e.loadHold(id)
	open := en != nil && h.cutRelocateStop(en) // not started by a stack.start since
	if open && !e.finishRelocateStop(ctx, en, h) {
		return
	}
	e.holdMu.Lock()
	e.unfinished = slices.DeleteFunc(e.unfinished, func(u string) bool { return u == id })
	e.holdMu.Unlock()
	if !open {
		return
	}
	e.finishHeldStop(en)
	if en, _ = e.loadHold(id); en == nil {
		return
	}
	if res, err := en.LoadResult(); err == nil && res != nil {
		e.deliver(res, nil)
	}
}

// finishRelocateStop completes a relocate stop an agent or node restart cut: the policies the
// stop had not set yet, then every container that was running before it. After a node restart
// Docker may have started those whose policy was not "no" yet; the others are down already and
// count as stopped by the hold, so a later stack.start HELD starts them again. It reports false
// when the Engine or the journal refuses a step. The stop then stays without a result (the
// central starts nothing on the other node) and TickHolds, or the next agent start, tries again;
// it is never undone.
func (e *Executor) finishRelocateStop(ctx context.Context, en *backup.Entry, h *holdRecord) bool {
	e.log().Warn("the agent restarted during a relocate stop: finishing it", "operation_id", en.OperationID, "stack", en.StackKey)
	h.State, h.Undo = holdStopping, false
	policyNo := h.PolicyNo
	order := make([]*holdContainer, 0, len(h.Containers))
	for i := range h.Containers {
		c := &h.Containers[i]
		policyNo = policyNo || c.PolicySet // an entry written before the field existed
		if c.WasRunning {
			order = append(order, c)
		}
	}
	if policyNo {
		for i := range h.Containers {
			c := &h.Containers[i]
			if !c.PolicySet {
				c.PolicySet = true
				if err := e.saveHold(en, h); err != nil {
					c.PolicySet = false
					return false
				}
			}
			want := container.RestartPolicy{Name: container.RestartPolicyDisabled}
			if _, err := e.API.ContainerUpdate(ctx, c.ID, client.ContainerUpdateOptions{RestartPolicy: &want}); err != nil && !cerrdefs.IsNotFound(err) {
				e.log().Warn("restart policy not set", "operation_id", en.OperationID, "container", c.Name, "error_class", errClass(err))
				return false
			}
		}
	}
	slices.SortStableFunc(order, func(a, b *holdContainer) int { return b.Order - a.Order }) // reverse start order
	for _, c := range order {
		if !c.StoppedByAgent {
			c.StoppedByAgent = true
			if err := e.saveHold(en, h); err != nil {
				c.StoppedByAgent = false
				return false
			}
		}
		if h.StoppedAt.IsZero() {
			h.StoppedAt = e.now()
		}
		// A container that is already stopped answers 304, no error.
		if _, err := e.API.ContainerStop(ctx, c.ID, client.ContainerStopOptions{}); err != nil && !cerrdefs.IsNotFound(err) {
			e.log().Warn("container not stopped", "operation_id", en.OperationID, "container", c.Name, "error_class", errClass(err))
			return false
		}
	}
	h.State, h.Undo, h.HeldAt = holdHeld, false, e.now()
	return e.saveHold(en, h) == nil
}

// failCutStop journals the result of a stop a restart cut and that did not end held.
func (e *Executor) failCutStop(id string) {
	e.journalFinish(TypeStackStop, &agentv1.OperationResult{OperationId: id,
		Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, Detail: "stop: " + interruptedDetail,
		TypedResult: &agentv1.OperationResult_StackStop{StackStop: &agentv1.StackStopResult{
			Failure: agentv1.StackFailure_STACK_FAILURE_STOP}}})
}

// interruptedStop is the result of a stop that the agent's restart cut short and that leaves the
// stack under the relocate hold en (its own, or the earlier one it ran under).
func interruptedStop(en *backup.Entry, h *holdRecord) *agentv1.StackStopResult {
	return &agentv1.StackStopResult{Failure: agentv1.StackFailure_STACK_FAILURE_STOP, Held: true,
		HoldOperationId: en.OperationID, PreviousPolicies: h.policies()}
}

// finishHeldStop gives a stop that reached "held" without a journaled result (the agent
// stopped between the two writes) its successful result.
func (e *Executor) finishHeldStop(en *backup.Entry) {
	if en.Result != nil {
		return
	}
	cur, h := e.loadHold(en.OperationID)
	if cur == nil {
		return
	}
	if h.Purpose == purposeRelocate && h.State == holdReleased {
		// Started by a stack.start before the cut stop could be finished: never a success, which
		// would let the central go on with the other node.
		e.failCutStop(en.OperationID)
		return
	}
	res := &agentv1.StackStopResult{Failure: agentv1.StackFailure_STACK_FAILURE_NONE, Held: h.State != holdReleased,
		PreviousPolicies: h.policies()}
	if res.Held {
		res.HoldOperationId = en.OperationID
	}
	for _, c := range h.Containers {
		if c.StoppedByAgent {
			res.Stopped = append(res.Stopped, c.Name)
		} else if !c.WasRunning {
			res.AlreadyStopped = append(res.AlreadyStopped, c.Name)
		}
	}
	if !h.StoppedAt.IsZero() {
		res.StoppedAtUnixMs = h.StoppedAt.UnixMilli()
	}
	e.journalFinish(TypeStackStop, &agentv1.OperationResult{OperationId: en.OperationID,
		Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED, TypedResult: &agentv1.OperationResult_StackStop{StackStop: res}})
}
