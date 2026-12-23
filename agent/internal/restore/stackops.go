package restore

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// stack.stop and stack.start (docs/dev/stage10-central-design.md, "New agent operations"):
// the specification's fixed operation "Ferma stack, avvia stack" as standalone operations,
// with the stage 6 stop order, the journal written before the first stop, and the
// guaranteed restart (hold.go).

const (
	defaultStackStop = 10 * time.Minute
	maxStackStop     = 60 * time.Minute
	maxListed        = 200
)

func validateStackStop(op *agentv1.Operation) error {
	p := op.GetStackStop()
	if p == nil {
		return invalid("stack.stop parameters missing")
	}
	if !stackKeyPattern.MatchString(p.GetStackKey()) {
		return invalid("invalid stack key")
	}
	switch p.GetPurpose() {
	case agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE, agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE:
	default:
		return invalid("invalid hold purpose")
	}
	if p.GetKeepStopped() && p.GetPurpose() != agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE {
		return invalid("keep_stopped needs a relocate stop")
	}
	if len(p.GetStackId()) > maxOperationIDLen {
		return invalid("invalid stack id")
	}
	return nil
}

func stackStopTimeout(op *agentv1.Operation) time.Duration {
	// The stop phase plus the restart of what was stopped when a stop fails.
	return bounded(op.GetStackStop().GetTimeoutS(), defaultStackStop, maxStackStop) + maxHealth
}

func validateStackStart(op *agentv1.Operation) error {
	p := op.GetStackStart()
	if p == nil {
		return invalid("stack.start parameters missing")
	}
	if !stackKeyPattern.MatchString(p.GetStackKey()) {
		return invalid("invalid stack key")
	}
	switch p.GetMode() {
	case agentv1.StackStartMode_STACK_START_MODE_HELD:
		if p.GetHoldOperationId() == "" || len(p.GetHoldOperationId()) > maxOperationIDLen {
			return invalid("hold operation id missing")
		}
	case agentv1.StackStartMode_STACK_START_MODE_CHECK:
	case agentv1.StackStartMode_STACK_START_MODE_LISTED:
		if len(p.GetContainers()) == 0 {
			return invalid("containers missing")
		}
	default:
		return invalid("invalid start mode")
	}
	if len(p.GetContainers()) > maxListed || len(p.GetPolicies()) > maxListed {
		return invalid("too many containers")
	}
	for _, c := range p.GetContainers() {
		if !containerNamePattern.MatchString(c) {
			return invalid("invalid container name")
		}
	}
	for _, c := range p.GetPolicies() {
		if !containerNamePattern.MatchString(c.GetContainer()) || !restartPolicies[c.GetName()] {
			return invalid("invalid policy")
		}
	}
	return nil
}

func stackStartTimeout(op *agentv1.Operation) time.Duration {
	return bounded(op.GetStackStart().GetHealthTimeoutS(), defaultHealth, maxHealth) + 5*time.Minute
}

// stackFailErr is a typed failure of stack.stop or stack.start.
type stackFailErr struct {
	code   agentv1.StackFailure
	detail string
}

func (f *stackFailErr) Error() string { return f.detail }

func sfail(code agentv1.StackFailure, what string) error {
	d := strings.ToLower(strings.TrimPrefix(code.String(), "STACK_FAILURE_"))
	if what != "" {
		d += ": " + what
	}
	return &stackFailErr{code: code, detail: d}
}

func setStackFailure(res *agentv1.OperationResult, opType string, code agentv1.StackFailure, onlyUnset bool) {
	switch t := res.GetTypedResult().(type) {
	case *agentv1.OperationResult_StackStop:
		if !onlyUnset || t.StackStop.Failure == agentv1.StackFailure_STACK_FAILURE_UNSPECIFIED {
			t.StackStop.Failure = code
		}
	case *agentv1.OperationResult_StackStart:
		if !onlyUnset || t.StackStart.Failure == agentv1.StackFailure_STACK_FAILURE_UNSPECIFIED {
			t.StackStart.Failure = code
		}
	default:
		if opType == TypeStackStop {
			res.TypedResult = &agentv1.OperationResult_StackStop{StackStop: &agentv1.StackStopResult{Failure: code}}
		} else {
			res.TypedResult = &agentv1.OperationResult_StackStart{StackStart: &agentv1.StackStartResult{Failure: code}}
		}
	}
}

// finishStack maps the run's outcome of a stack operation (a start that was cancelled went
// on to the end and still reports its health).
func finishStack(ctx context.Context, opType string, res *agentv1.OperationResult, err error, stopping bool) *agentv1.OperationResult {
	var fe *stackFailErr
	cancelled := errors.Is(ctx.Err(), context.Canceled)
	switch {
	case errors.As(err, &fe):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, bound(fe.Error())
		if fe.code == agentv1.StackFailure_STACK_FAILURE_CANCELLED {
			res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED
		}
		setStackFailure(res, opType, fe.code, false)
	case err == nil && cancelled && opType != TypeStackStop: // a stop that ended is a success
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED, "cancelled"
		setStackFailure(res, opType, agentv1.StackFailure_STACK_FAILURE_CANCELLED, false)
	case err == nil:
		res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
		setStackFailure(res, opType, agentv1.StackFailure_STACK_FAILURE_NONE, true)
	case errors.Is(ctx.Err(), context.DeadlineExceeded):
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT, "timed_out"
		code := agentv1.StackFailure_STACK_FAILURE_STOP
		if opType == TypeStackStart {
			code = agentv1.StackFailure_STACK_FAILURE_START
		}
		setStackFailure(res, opType, code, false)
	case cancelled:
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED, "cancelled"
		if stopping {
			res.Detail = "cancelled: agent_stopping"
		}
		setStackFailure(res, opType, agentv1.StackFailure_STACK_FAILURE_CANCELLED, false)
	default:
		res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, bound("docker: "+firstLine(err.Error()))
		setStackFailure(res, opType, agentv1.StackFailure_STACK_FAILURE_DOCKER, false)
	}
	return res
}

// holdContainers builds the hold's container list: the stage 6 order of the running ones
// (dependencies, network namespace, start time), the previous restart policies.
func (e *Executor) holdContainers(st *inventory.Stack) []holdContainer {
	return e.holdContainersWith(st, nil)
}

// holdContainersWith is holdContainers where the containers wasRunning reports count as
// running too: they are in the start order although a hold already stopped them.
func (e *Executor) holdContainersWith(st *inventory.Stack, wasRunning func(id string) bool) []holdContainer {
	members := make([]backup.Member, 0, len(st.Containers))
	byID := map[string]*inventory.Container{}
	for _, c := range st.Containers {
		byID[c.Inspect.ID] = c
		m := backup.Member{ID: c.Inspect.ID, Name: c.Name}
		if c.Compose != nil {
			m.Service = c.Compose.GetService()
			for _, d := range c.Compose.GetDependsOn() {
				m.DependsOn = append(m.DependsOn, backup.Dependency{Service: d.GetService(), Condition: d.GetCondition()})
			}
		}
		if s := c.Inspect.State; s != nil {
			m.Running = s.Running
			if t, err := time.Parse(time.RFC3339Nano, s.StartedAt); err == nil {
				m.StartedAt = t
			}
		}
		m.Running = m.Running || wasRunning != nil && wasRunning(m.ID)
		if hc := c.Inspect.HostConfig; hc != nil {
			if nm := string(hc.NetworkMode); strings.HasPrefix(nm, "container:") {
				m.NetworkTarget = strings.TrimPrefix(nm, "container:")
			}
		}
		members = append(members, m)
	}
	order := backup.ComputeOrder(members)
	pos := map[string]int{}
	for i, id := range order.Start {
		pos[id] = i
	}
	rec, _ := e.policyStore().load(st.Key, e.now())
	out := make([]holdContainer, 0, len(members))
	for _, m := range members {
		c := byID[m.ID]
		hc := holdContainer{ID: m.ID, Name: m.Name, WasRunning: m.Running, Order: -1, Service: m.Service, Policy: "no"}
		if c.Compose != nil {
			hc.OneOff = c.Compose.GetOneoff()
		}
		if p, ok := pos[m.ID]; ok {
			hc.Order = p
		}
		if h := c.Inspect.HostConfig; h != nil {
			if n := string(h.RestartPolicy.Name); n != "" {
				hc.Policy = n
			}
			hc.MaxRetries = uint32(max(h.RestartPolicy.MaximumRetryCount, 0))
		}
		// Already "no" and journaled by restore.restart_policy SET_NO: that one is the previous.
		if j, ok := rec.get(m.ID); ok && hc.Policy == "no" {
			hc.Policy, hc.MaxRetries = j.Policy, j.MaxRetries
		}
		for _, w := range order.Waits[m.ID] {
			cond := condStarted
			if w.Want == backup.WantHealthy {
				cond = condHealthy
			}
			if dep := byID[w.ID]; dep != nil {
				hc.Waits = append(hc.Waits, holdWait{Name: dep.Name, Cond: cond})
			}
		}
		out = append(out, hc)
	}
	return out
}

// stackVolumes are the named volumes the stack's containers mount, with those already known,
// sorted. A hold records them because stack.remove needs them after the containers are gone.
func stackVolumes(st *inventory.Stack, known []string) []string {
	out := slices.Clone(known)
	for _, c := range st.Containers {
		for _, m := range c.Inspect.Mounts {
			if m.Type == mount.TypeVolume && m.Name != "" {
				out = append(out, m.Name)
			}
		}
	}
	slices.Sort(out)
	return slices.Compact(out)
}

func runStackStop(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetStackStop()
	res := &agentv1.StackStopResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackStop{StackStop: res}}
	r.progress("check", -1)
	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return out, err
	}
	st := scan.Stack(p.GetStackKey())
	relocate := p.GetPurpose() == agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE
	if st == nil || len(st.Containers) == 0 {
		if relocate && p.GetSetRestartPolicyNo() {
			// Nothing of that key on the node: the rollback gate and the remnants rely on it.
			res.Failure = agentv1.StackFailure_STACK_FAILURE_STACK_UNKNOWN
			r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "no container of %s on this node: nothing to stop", p.GetStackKey())
			return out, nil
		}
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_STACK_UNKNOWN, p.GetStackKey())
	}
	if other, oh := e.activeHold(p.GetStackKey()); other != nil && other.OperationID != r.id {
		if relocate && oh.Purpose == purposeRelocate && (oh.State == holdHeld || oh.leftStopping()) {
			e.journalStart(r.id, TypeStackStop, st.Key)
			return e.stopHeldAgain(ctx, r, p, st, other, oh)
		}
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_HELD, "")
	}
	if p.GetKeepStopped() {
		return e.stopRemnant(ctx, r, p, st)
	}
	h := &holdRecord{Purpose: purposeName(p.GetPurpose()), State: holdStopping, IdleTimeoutS: p.GetHoldIdleTimeoutS(),
		Containers: e.holdContainers(st), Volumes: stackVolumes(st, nil), PolicyNo: p.GetSetRestartPolicyNo()}
	if h.IdleTimeoutS == 0 {
		h.IdleTimeoutS = uint32(defaultHoldIdle / time.Second)
	}
	h.IdleTimeoutS = min(h.IdleTimeoutS, uint32(maxHoldIdle/time.Second))
	for _, c := range h.Containers {
		res.PreviousPolicies = append(res.PreviousPolicies, &agentv1.RestoreContainerPolicy{
			Container: c.Name, Name: c.Policy, MaxRetries: c.MaxRetries})
	}
	en := &backup.Entry{OperationID: r.id, Kind: TypeStackStop, StackKey: st.Key, CreatedAt: e.now()}
	// The journal first: nothing changes before the hold is on disk.
	if err := e.saveHold(en, h); err != nil {
		e.log().Warn("hold not written: nothing stopped", "operation_id", r.id, "error", err.Error())
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_JOURNAL, "")
	}
	r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "hold of %s written (%s)", st.Key, h.Purpose)
	if relocate {
		// From here an agent shutdown (docker stop, a node reboot) lets the stop go on, and what
		// it does not finish the next start does (finishRelocateStop). A cancel by the central
		// still undoes it.
		e.keepOnShutdown(r.id)
		defer e.keepOnShutdown("")
	}
	health := 5 * time.Minute
	undo := func(code agentv1.StackFailure, what string) error {
		r.logf(agentv1.LogLevel_LOG_LEVEL_WARN, "stop failed (%s): starting again what was stopped", strings.ToLower(code.String()))
		rel := e.releaseHold(context.WithoutCancel(ctx), en, h, releasedByStopFailed, true, nil, health,
			func(f string, a ...any) { r.logf(agentv1.LogLevel_LOG_LEVEL_WARN, f, a...) })
		res.Held, res.Containers = false, rel.states
		return sfail(code, what)
	}

	if p.GetSetRestartPolicyNo() {
		r.progress("restart_policy", -1)
		for i := range h.Containers {
			c := &h.Containers[i]
			c.PolicySet = true
			if err := e.saveHold(en, h); err != nil {
				c.PolicySet = false
				return out, undo(agentv1.StackFailure_STACK_FAILURE_JOURNAL, "")
			}
			want := container.RestartPolicy{Name: container.RestartPolicyDisabled}
			if _, err := e.API.ContainerUpdate(ctx, c.ID, client.ContainerUpdateOptions{RestartPolicy: &want}); err != nil {
				return out, undo(agentv1.StackFailure_STACK_FAILURE_POLICY, "container_update: "+c.Name)
			}
		}
		r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "restart policy set to \"no\" on %d containers", len(h.Containers))
	}

	r.progress("stop", -1)
	stopCtx, cancel := context.WithTimeout(ctx, bounded(p.GetTimeoutS(), defaultStackStop, maxStackStop))
	defer cancel()
	byID := map[string]*holdContainer{}
	var order []*holdContainer
	for i := range h.Containers {
		c := &h.Containers[i]
		byID[c.ID] = c
		if c.WasRunning {
			order = append(order, c)
		} else {
			res.AlreadyStopped = append(res.AlreadyStopped, c.Name)
		}
	}
	slices.SortStableFunc(order, func(a, b *holdContainer) int { return b.Order - a.Order }) // reverse start order
	for _, c := range order {
		if ctx.Err() != nil {
			if errors.Is(ctx.Err(), context.Canceled) {
				return out, undo(agentv1.StackFailure_STACK_FAILURE_CANCELLED, "")
			}
			return out, undo(agentv1.StackFailure_STACK_FAILURE_STOP, "timed_out")
		}
		c.StoppedByAgent = true
		if err := e.saveHold(en, h); err != nil {
			c.StoppedByAgent = false
			return out, undo(agentv1.StackFailure_STACK_FAILURE_JOURNAL, "")
		}
		if h.StoppedAt.IsZero() {
			h.StoppedAt = e.now()
		}
		r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "stopping %s", c.Name)
		if _, err := e.API.ContainerStop(stopCtx, c.ID, client.ContainerStopOptions{}); err != nil && !cerrdefs.IsNotFound(err) {
			if errors.Is(ctx.Err(), context.Canceled) {
				return out, undo(agentv1.StackFailure_STACK_FAILURE_CANCELLED, "")
			}
			return out, undo(agentv1.StackFailure_STACK_FAILURE_STOP, c.Name)
		}
		res.Stopped = append(res.Stopped, c.Name)
	}
	if errors.Is(ctx.Err(), context.Canceled) {
		// Cancelled while the last one stopped: undone like any other cancel. From here on the
		// stop is done and reported as held.
		return out, undo(agentv1.StackFailure_STACK_FAILURE_CANCELLED, "")
	}
	h.State, h.HeldAt = holdHeld, e.now()
	if err := e.saveHold(en, h); err != nil {
		return out, undo(agentv1.StackFailure_STACK_FAILURE_JOURNAL, "")
	}
	res.Held, res.HoldOperationId = true, r.id
	if !h.StoppedAt.IsZero() {
		res.StoppedAtUnixMs = h.StoppedAt.UnixMilli()
	}
	stateCtx, done := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer done()
	res.Containers = e.containerStates(stateCtx, h.Containers)
	r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "stack held stopped: %d stopped, %d already stopped", len(res.Stopped), len(res.AlreadyStopped))
	return out, nil
}

// containerStates reads the state of the hold's containers (gone ones are "missing").
func (e *Executor) containerStates(ctx context.Context, cs []holdContainer) []*agentv1.RestoreContainerState {
	var out []*agentv1.RestoreContainerState
	for _, c := range cs {
		st, err := e.containerUp(ctx, c.Name, nil)
		if err != nil {
			st = &agentv1.RestoreContainerState{Name: c.Name, Status: "missing"}
		}
		out = append(out, st)
	}
	return out
}

func runStackStart(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetStackStart()
	res := &agentv1.StackStartResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackStart{StackStart: res}}
	health := bounded(p.GetHealthTimeoutS(), defaultHealth, maxHealth)
	// A start goes on to the end even when cancelled (guaranteed restart).
	deadline, ok := ctx.Deadline()
	if !ok {
		deadline = e.now().Add(health + 5*time.Minute)
	}
	wctx, cancel := context.WithDeadline(context.WithoutCancel(ctx), deadline)
	defer cancel()
	logf := func(f string, a ...any) { r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, f, a...) }
	mode := p.GetMode()
	if mode == agentv1.StackStartMode_STACK_START_MODE_HELD {
		en, h := e.loadHold(p.GetHoldOperationId())
		if en == nil || h.State == holdReleased {
			// Pruned meanwhile (every container was recreated): the stack may be under the hold
			// of a later relocate stop, which must not outlive this start.
			if cur, ch := e.activeHold(p.GetStackKey()); cur != nil && ch.Purpose == purposeRelocate {
				r.logf(agentv1.LogLevel_LOG_LEVEL_WARN, "hold %s is gone: releasing the current one, %s", p.GetHoldOperationId(), cur.OperationID)
				en, h = cur, ch
			}
		}
		if en != nil && h.State != holdReleased && en.StackKey == p.GetStackKey() {
			r.progress("start", -1)
			rel := e.releaseHold(wctx, en, h, releasedByStart, p.GetRestoreRestartPolicy(), p.GetPolicies(), health, logf)
			e.finishHeldStop(en) // a stop cut by a restart and not finished yet has no result
			res.Started, res.AlreadyRunning, res.Missing = rel.started, rel.alreadyRunning, rel.missing
			res.PoliciesRestored, res.HoldReleased, res.Healthy, res.Containers = rel.policiesRestored, true, rel.healthy, rel.states
			if rel.healthy {
				res.HealthyAtUnixMs = rel.healthyAt.UnixMilli()
				return out, nil
			}
			return out, sfail(agentv1.StackFailure_STACK_FAILURE_NOT_HEALTHY, downNames(rel.states))
		}
		if len(p.GetContainers()) == 0 {
			return out, sfail(agentv1.StackFailure_STACK_FAILURE_HOLD_NOT_FOUND, "")
		}
		r.logf(agentv1.LogLevel_LOG_LEVEL_WARN, "hold %s not found: starting the listed containers", p.GetHoldOperationId())
		mode = agentv1.StackStartMode_STACK_START_MODE_LISTED
	}
	r.progress("check", -1)
	scan, err := e.Scanner.Scan(wctx)
	if err != nil {
		return out, err
	}
	st := scan.Stack(p.GetStackKey())
	var names []string
	if mode == agentv1.StackStartMode_STACK_START_MODE_CHECK {
		if st == nil || len(st.Containers) == 0 {
			return out, sfail(agentv1.StackFailure_STACK_FAILURE_STACK_UNKNOWN, p.GetStackKey())
		}
		for _, c := range st.Containers {
			if c.Compose == nil || !c.Compose.GetOneoff() {
				names = append(names, c.Name)
			}
		}
	} else {
		r.progress("start", -1)
		if p.GetRestoreRestartPolicy() && len(p.GetPolicies()) > 0 {
			res.PoliciesRestored = e.putBackPolicies(wctx, &holdRecord{}, p.GetPolicies(), logf)
		}
		for _, n := range p.GetContainers() {
			insp, err := e.API.ContainerInspect(wctx, n, client.ContainerInspectOptions{})
			if cerrdefs.IsNotFound(err) {
				res.Missing = append(res.Missing, n)
				continue
			}
			if err != nil {
				return out, err
			}
			names = append(names, n)
			if insp.Container.State != nil && insp.Container.State.Running {
				res.AlreadyRunning = append(res.AlreadyRunning, n)
				continue
			}
			logf("starting %s", n)
			if _, err := e.API.ContainerStart(wctx, n, client.ContainerStartOptions{}); err != nil {
				r.logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "could not start %s: %s", n, bound(err.Error()))
				continue
			}
			res.Started = append(res.Started, n)
		}
	}
	r.progress("health", -1)
	states, up, upAt := e.waitHealthy(wctx, names, health, nil)
	res.Containers, res.Healthy = states, up
	if up {
		res.HealthyAtUnixMs = upAt.UnixMilli()
		return out, nil
	}
	if len(names) == 0 {
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_START, "no container")
	}
	return out, sfail(agentv1.StackFailure_STACK_FAILURE_NOT_HEALTHY, downNames(states))
}

func downNames(states []*agentv1.RestoreContainerState) string {
	var down []string
	for _, s := range states {
		if !s.GetUp() {
			down = append(down, s.GetName())
		}
	}
	return strings.Join(down, ", ")
}

// waitHealthy waits until every named container is up (containerUp) and has stayed up,
// with the same restart count, for the stability window (stage 6 health rule, 10 s; stage
// 10 integrator note 6), or until limit. It returns the last states, whether all are up,
// and when they all were.
func (e *Executor) waitHealthy(ctx context.Context, names []string, limit time.Duration, oneShot map[string]bool) (
	[]*agentv1.RestoreContainerState, bool, time.Time) {
	window := e.Stability
	if window <= 0 {
		window = 10 * time.Second
	}
	// Real time (not e.Now, which tests freeze): the window and the timeout are durations.
	deadline := time.Now().Add(limit)
	type track struct {
		since    time.Time
		restarts uint32
	}
	seen := map[string]*track{}
	for {
		now := time.Now()
		var states []*agentv1.RestoreContainerState
		all := true
		var upAt time.Time
		for _, n := range names {
			st, err := e.containerUp(ctx, n, oneShot)
			if err != nil {
				st = &agentv1.RestoreContainerState{Name: n, Status: "missing"}
			}
			states = append(states, st)
			if !st.GetUp() {
				delete(seen, n)
				all = false
				continue
			}
			t := seen[n]
			if t == nil || t.restarts != st.GetRestartCount() {
				t = &track{since: now, restarts: st.GetRestartCount()}
				seen[n] = t
			}
			if now.Sub(t.since) < window {
				all = false
			}
			if t.since.After(upAt) {
				upAt = t.since
			}
		}
		if all {
			if upAt.IsZero() {
				upAt = now
			}
			return states, true, upAt
		}
		if !now.Before(deadline) || ctx.Err() != nil {
			return states, false, time.Time{}
		}
		select {
		case <-ctx.Done():
		case <-time.After(min(e.poll(), max(deadline.Sub(now), time.Millisecond))):
		}
	}
}

// RecoverAll is called at agent start, before the channel opens: leftover restore service
// containers are removed, operations left running end as interrupted, and the holds are
// recovered (guaranteed restart).
func (e *Executor) RecoverAll(ctx context.Context) (int, error) {
	n, err := e.Recover(ctx)
	e.recoverJournal()
	e.recoverHolds(ctx)
	return n, err
}
