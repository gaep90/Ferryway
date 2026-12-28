package restore

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/dockerfake"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// A stack left stopped by a RELOCATE hold that runs again (docker start, a redeploy): the next
// RELOCATE stop must stop it under the first hold. Invented names only ("wb10-…").

const (
	inPlace = agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE
	wbKey   = "compose:wb10-app"
	wbWeb   = "wb10-app-web-1"
	wbDB    = "wb10-app-db-1"
)

// heldRemnant is a harness whose stack is held stopped by the RELOCATE stop "c1".
func heldRemnant(t *testing.T) (*harness, *backup.Journal) {
	t.Helper()
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	res, _ := h.do(stopOp("c1", relocate))
	if r := res.GetStackStop(); !r.GetHeld() || r.GetHoldOperationId() != "c1" {
		t.Fatalf("first stop: %v", res)
	}
	h.f.stopped = nil
	return h, j
}

// recreate replaces a container by a new one of the same name with its own restart policy, as
// a redeploy does; it runs.
func recreate(h *harness, service, policy string) string {
	c := composeContainer("wb10-app", service, "running")
	h.f.RemoveContainer(dockerfake.ID(c.Name))
	c.ID, c.Restart = dockerfake.ID(c.Name+"/new"), policy
	h.f.AddContainer(c.JSON())
	h.f.status[c.Name] = "running"
	return c.ID
}

func (h *harness) policyOf(t *testing.T, id string) string {
	t.Helper()
	p, ok := h.f.updates[id]
	if !ok {
		t.Fatalf("policy of %s never changed", id)
	}
	return string(p.Name)
}

func wantHeldBy(t *testing.T, r *agentv1.StackStopResult, hold string) {
	t.Helper()
	if !r.GetHeld() || r.GetHoldOperationId() != hold {
		t.Fatalf("held %t by %q, want %q: %v", r.GetHeld(), r.GetHoldOperationId(), hold, r)
	}
}

func TestRelocateStopAgainAfterStartByHand(t *testing.T) {
	h, _ := heldRemnant(t)
	h.f.status[wbWeb] = "running"
	res, rej := h.do(stopOp("c2", relocate))
	r := res.GetStackStop()
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetFailure() != agentv1.StackFailure_STACK_FAILURE_NONE {
		t.Fatalf("second stop: %v %v", res, rej)
	}
	wantHeldBy(t, r, "c1")
	if !slices.Equal(h.f.stopped, []string{wbWeb}) || !slices.Equal(r.GetStopped(), []string{wbWeb}) || len(h.f.started) != 0 {
		t.Fatalf("stopped %v, reported %v, started %v", h.f.stopped, r.GetStopped(), h.f.started)
	}
	if r.GetStoppedAtUnixMs() == 0 {
		t.Fatal("no stop time")
	}
	// The policies of before the first hold, not the "no" that hold set.
	prev := map[string]string{}
	for _, p := range r.GetPreviousPolicies() {
		prev[p.GetContainer()] = p.GetName()
	}
	if prev[wbWeb] != "unless-stopped" || prev[wbDB] != "always" {
		t.Fatalf("previous policies: %v", prev)
	}
	if h.policyOf(t, dockerfake.ID(wbWeb)) != "no" {
		t.Fatal("policy not \"no\"")
	}
	// Nothing runs: another stop is a success that stops nothing.
	res, _ = h.do(stopOp("c3", relocate))
	wantHeldBy(t, res.GetStackStop(), "c1")
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(res.GetStackStop().GetStopped()) != 0 {
		t.Fatalf("third stop: %v", res)
	}
	// An in-place stop is still refused.
	res, _ = h.do(stopOp("p1", inPlace))
	if res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_HELD {
		t.Fatalf("in-place stop of a relocated stack: %v", res)
	}
	// The first hold's start still brings back the whole stack.
	res, _ = h.do(startOp("s1", "c1", agentv1.StackStartMode_STACK_START_MODE_HELD))
	if !slices.Equal(res.GetStackStart().GetStarted(), []string{wbDB, wbWeb}) || h.e.Held(wbKey) {
		t.Fatalf("start: %v", res)
	}
	if h.policyOf(t, dockerfake.ID(wbWeb)) != "unless-stopped" || h.policyOf(t, dockerfake.ID(wbDB)) != "always" {
		t.Fatalf("policies not put back: %v", h.f.updates)
	}
}

func TestRelocateStopAgainAfterRecreate(t *testing.T) {
	h, _ := heldRemnant(t)
	web := recreate(h, "web", "always")
	extra := composeContainer("wb10-app", "extra", "running")
	h.f.AddContainer(extra.JSON())
	res, _ := h.do(stopOp("c2", relocate))
	r := res.GetStackStop()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("second stop: %v", res)
	}
	wantHeldBy(t, r, "c1")
	got := slices.Sorted(slices.Values(h.f.stopped))
	if !slices.Equal(got, []string{"wb10-app-extra-1", wbWeb}) || len(h.f.started) != 0 {
		t.Fatalf("stopped %v, started %v", got, h.f.started)
	}
	// Policy "no" on the new containers too: a node restart does not start them.
	if h.policyOf(t, web) != "no" || h.policyOf(t, extra.ID) != "no" {
		t.Fatalf("policies: %v", h.f.updates)
	}
	// The hold covers them: its start finds them and puts back their policies.
	res, _ = h.do(startOp("s1", "c1", agentv1.StackStartMode_STACK_START_MODE_HELD))
	s := res.GetStackStart()
	if len(s.GetMissing()) != 0 || !s.GetHealthy() || !slices.Contains(s.GetStarted(), wbWeb) || !slices.Contains(s.GetStarted(), "wb10-app-extra-1") {
		t.Fatalf("start: %v", res)
	}
	if h.policyOf(t, web) != "unless-stopped" || h.policyOf(t, extra.ID) != "unless-stopped" {
		t.Fatalf("policies not put back: %v", h.f.updates)
	}
}

// A stop that fails under the hold starts nothing again: the stack runs on another node.
func TestRelocateStopAgainFailureStartsNothing(t *testing.T) {
	h, j := heldRemnant(t)
	h.f.status[wbWeb], h.f.status[wbDB] = "running", "running"
	h.f.stopErr[wbWeb] = errors.New("engine: stop timed out")
	res, _ := h.do(stopOp("c2", relocate))
	r := res.GetStackStop()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || r.GetFailure() != agentv1.StackFailure_STACK_FAILURE_STOP {
		t.Fatalf("stop: %v", res)
	}
	wantHeldBy(t, r, "c1")
	// The one that fails does not keep the others running.
	if !slices.Equal(h.f.stopped, []string{wbDB}) || len(h.f.started) != 0 {
		t.Fatalf("stopped %v, started %v", h.f.stopped, h.f.started)
	}
	if en, _ := j.Load("c1"); holdOf(en).State != holdHeld {
		t.Fatalf("hold: %+v", holdOf(en))
	}
	// The next one succeeds.
	delete(h.f.stopErr, wbWeb)
	if res, _ = h.do(stopOp("c3", relocate)); res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || h.f.status[wbWeb] != "exited" {
		t.Fatalf("next stop: %v", res)
	}
}

func TestRelocateStopAgainCancelledStartsNothing(t *testing.T) {
	h, _ := heldRemnant(t)
	h.f.status[wbWeb], h.f.status[wbDB] = "running", "running"
	h.f.onStop = func(string) { h.e.Cancel("c2") }
	res, _ := h.do(stopOp("c2", relocate))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED {
		t.Fatalf("stop: %v", res)
	}
	wantHeldBy(t, res.GetStackStop(), "c1")
	if len(h.f.started) != 0 {
		t.Fatalf("started: %v", h.f.started)
	}
}

// Every container was stopped when the cancel came: that is a success, or the central would say
// that the stack still runs on two nodes.
func TestRelocateStopAgainCancelledAtTheEnd(t *testing.T) {
	h, _ := heldRemnant(t)
	h.f.status[wbDB] = "running"
	h.f.onStop = func(string) { h.e.Cancel("c2") }
	res, _ := h.do(stopOp("c2", relocate))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || h.f.status[wbDB] != "exited" {
		t.Fatalf("stop: %v", res)
	}
	wantHeldBy(t, res.GetStackStop(), "c1")
}

// The agent stops while it stops the stack again: at its next start nothing is started, the
// hold stays and the operation ends as interrupted (never "unknown" for the central).
func TestRelocateStopAgainInterrupted(t *testing.T) {
	h, j := heldRemnant(t)
	h.f.status[wbWeb], h.f.status[wbDB] = "running", "running"
	checked := false
	h.f.onStop = func(string) {
		if checked {
			return
		}
		checked = true
		restarted := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: j, Poll: time.Millisecond, Stability: time.Millisecond}
		restarted.recoverJournal()
		restarted.recoverHolds(context.Background())
		if len(h.f.started) != 0 || !restarted.Held(wbKey) {
			t.Errorf("after the restart: started %v, held %t", h.f.started, restarted.Held(wbKey))
		}
		wantInterrupted(t, restarted, "c2", "c1")
	}
	h.do(stopOp("c2", relocate))
	if !checked {
		t.Fatal("nothing was stopped")
	}
}

// Every container was recreated and the agent restarted: the hold was pruned (its containers are
// gone); the stop takes a new hold, and a start that names the first one releases it.
func TestRelocateStopAfterRecreateAndAgentRestart(t *testing.T) {
	h, j := heldRemnant(t)
	h.f.RemoveContainer(dockerfake.ID("wb10-app-job-1"))
	web, db := recreate(h, "web", "always"), recreate(h, "db", "always")
	h.e = &Executor{API: h.f, Scanner: h.e.Scanner, Identity: h.e.Identity, Journal: j, Poll: time.Millisecond,
		Stability: time.Millisecond, helper: h.e.helper}
	h.e.recoverJournal()
	h.e.recoverHolds(context.Background())
	if len(h.f.started) != 0 {
		t.Fatalf("started at the agent's start: %v", h.f.started)
	}
	res, _ := h.do(stopOp("c2", relocate))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(h.f.stopped) != 2 {
		t.Fatalf("stop: %v, stopped %v", res, h.f.stopped)
	}
	wantHeldBy(t, res.GetStackStop(), "c2")
	for _, id := range []string{web, db} {
		if p := h.f.updates[id]; p.Name != container.RestartPolicyDisabled {
			t.Fatalf("policy of %s: %+v", id, p)
		}
	}
	res, _ = h.do(startOp("s1", "c1", agentv1.StackStartMode_STACK_START_MODE_HELD, wbWeb, wbDB))
	if !res.GetStackStart().GetHealthy() || h.e.Held(wbKey) || h.policyOf(t, web) != "always" {
		t.Fatalf("start with the pruned hold's id: %v, held %t", res, h.e.Held(wbKey))
	}
}

// ---- keep_stopped: the stop of a remnant with no hold on this node (the origin could not be
// reached when the stack moved): the stack must never be started again here.

func remnantOp(id string) *agentv1.Operation {
	op := stopOp(id, relocate)
	op.GetStackStop().KeepStopped = true
	return op
}

func TestRemnantStopWithoutAHold(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	res, _ := h.do(remnantOp("k1"))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("stop: %v", res)
	}
	r := res.GetStackStop()
	wantHeldBy(t, r, "k1")
	if !slices.Equal(h.f.stopped, []string{wbWeb, wbDB}) || !slices.Equal(r.GetAlreadyStopped(), []string{"wb10-app-job-1"}) || r.GetStoppedAtUnixMs() == 0 {
		t.Fatalf("stopped %v: %v", h.f.stopped, r)
	}
	en, err := j.Load("k1")
	if err != nil || en.State != journalHeld || holdOf(en).State != holdHeld || holdOf(en).StoppedAt.IsZero() {
		t.Fatalf("entry %+v, hold %+v, %v", en, holdOf(en), err)
	}
	// A start by hold id brings the whole stack back, policies included.
	res, _ = h.do(startOp("s1", "k1", agentv1.StackStartMode_STACK_START_MODE_HELD))
	if !slices.Equal(res.GetStackStart().GetStarted(), []string{wbDB, wbWeb}) || h.e.Held(wbKey) {
		t.Fatalf("start: %v", res)
	}
	if h.policyOf(t, dockerfake.ID(wbWeb)) != "unless-stopped" || h.policyOf(t, dockerfake.ID(wbDB)) != "always" {
		t.Fatalf("policies not put back: %v", h.f.updates)
	}
}

func TestRemnantStopFailureStartsNothing(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	h.f.stopErr[wbDB] = errors.New("engine: stop timed out")
	res, _ := h.do(remnantOp("k1"))
	r := res.GetStackStop()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || r.GetFailure() != agentv1.StackFailure_STACK_FAILURE_STOP {
		t.Fatalf("stop: %v", res)
	}
	wantHeldBy(t, r, "k1")
	if !slices.Equal(h.f.stopped, []string{wbWeb}) || len(h.f.started) != 0 {
		t.Fatalf("stopped %v, started %v", h.f.stopped, h.f.started)
	}
	if h.policyOf(t, dockerfake.ID(wbWeb)) != "no" || h.policyOf(t, dockerfake.ID(wbDB)) != "no" {
		t.Fatalf("policies: %v", h.f.updates)
	}
	if en, _ := j.Load("k1"); holdOf(en).State != holdHeld {
		t.Fatalf("hold: %+v", holdOf(en))
	}
	// The next stop works under that hold.
	delete(h.f.stopErr, wbDB)
	res, _ = h.do(remnantOp("k2"))
	wantHeldBy(t, res.GetStackStop(), "k1")
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || h.f.status[wbDB] != "exited" || len(h.f.started) != 0 {
		t.Fatalf("next stop: %v, started %v", res, h.f.started)
	}
	res, _ = h.do(startOp("s1", "k1", agentv1.StackStartMode_STACK_START_MODE_HELD))
	if !slices.Equal(res.GetStackStart().GetStarted(), []string{wbDB, wbWeb}) || h.policyOf(t, dockerfake.ID(wbDB)) != "always" {
		t.Fatalf("start: %v, policies %v", res, h.f.updates)
	}
}

func TestRemnantStopCancelledStartsNothing(t *testing.T) {
	h := newHarness(t)
	withJournal(t, h)
	holdStack(h)
	h.f.onStop = func(string) { h.e.Cancel("k1") }
	res, _ := h.do(remnantOp("k1"))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || len(h.f.started) != 0 {
		t.Fatalf("stop: %v, started %v", res, h.f.started)
	}
	wantHeldBy(t, res.GetStackStop(), "k1")
}

// The agent stops while it stops a remnant for the first time: its next start starts nothing,
// the hold becomes "held" and the operation ends as failed, naming that hold.
func TestRemnantStopInterrupted(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	checked := false
	h.f.onStop = func(string) {
		if checked {
			return
		}
		checked = true
		restarted := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: j, Poll: time.Millisecond, Stability: time.Millisecond}
		restarted.recoverJournal()
		restarted.recoverHolds(context.Background())
		if len(h.f.started) != 0 {
			t.Errorf("started at the agent's start: %v", h.f.started)
		}
		if en, _ := j.Load("k1"); holdOf(en).State != holdHeld {
			t.Errorf("hold after the restart: %+v", holdOf(en))
		}
		wantInterrupted(t, restarted, "k1", "k1")
	}
	h.do(remnantOp("k1"))
	if !checked {
		t.Fatal("nothing was stopped")
	}
}

// wantInterrupted: the Resync carries the operation as failed under that hold.
func wantInterrupted(t *testing.T, e *Executor, op, hold string) {
	t.Helper()
	for _, je := range e.ResyncEntries(nil) {
		if je.GetOperationId() != op {
			continue
		}
		r := je.GetRestoreResult().GetStackStop()
		if je.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
			r.GetFailure() != agentv1.StackFailure_STACK_FAILURE_STOP || !r.GetHeld() || r.GetHoldOperationId() != hold {
			t.Errorf("interrupted stop in the resync: %v", je)
		}
		if len(r.GetPreviousPolicies()) == 0 {
			t.Errorf("no previous policies: %v", je)
		}
		return
	}
	t.Errorf("%s is not in the resync", op)
}

// keep_stopped belongs to a relocate stop: an in-place stop must always bring the stack back.
func TestKeepStoppedNeedsRelocate(t *testing.T) {
	h := newHarness(t)
	op := stopOp("p1", inPlace)
	op.GetStackStop().KeepStopped = true
	if _, rej := h.do(op); rej.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
		t.Fatalf("not refused: %v", rej)
	}
}
