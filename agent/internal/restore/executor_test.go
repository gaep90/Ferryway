package restore

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func policyOp(id string) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeRestartPolicy,
		TypedParams: &agentv1.Operation_RestoreRestartPolicy{RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{
			StackKey: "compose:wa10-app", Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO}}}
}

func TestRejections(t *testing.T) {
	h := newHarness(t)
	cases := []struct {
		name string
		op   *agentv1.Operation
		want agentv1.RejectReason
	}{
		{"unknown type", &agentv1.Operation{OperationId: "a1", Type: "restore.unknown"}, agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE},
		{"no params", &agentv1.Operation{OperationId: "a2", Type: TypeData}, agentv1.RejectReason_REJECT_REASON_INVALID},
		{"expired", func() *agentv1.Operation {
			op := policyOp("a3")
			op.DeadlineUnixMs = time.Now().Add(-time.Second).UnixMilli()
			return op
		}(), agentv1.RejectReason_REJECT_REASON_EXPIRED},
		{"bad stack key", &agentv1.Operation{OperationId: "a4", Type: TypeRestartPolicy,
			TypedParams: &agentv1.Operation_RestoreRestartPolicy{RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{
				StackKey: "compose:../x", Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO}}},
			agentv1.RejectReason_REJECT_REASON_INVALID},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			res, rej := h.do(c.op)
			if res != nil || rej.GetReason() != c.want {
				t.Fatalf("got %v / %v, want reject %v", res, rej, c.want)
			}
		})
	}
	// Executed once: the same id again is a duplicate.
	if res, _ := h.do(policyOp("b1")); res == nil {
		t.Fatal("first run should answer a result")
	}
	if _, rej := h.do(policyOp("b1")); rej.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("want DUPLICATE, got %v", rej)
	}
}

// An agent restart loses the in-memory ids: the record in the state directory still makes
// a resent id a DUPLICATE (a restore.data must never run restic restore --delete twice).
func TestExecutedIDSurvivesRestart(t *testing.T) {
	dir := t.TempDir()
	h := newHarness(t)
	h.e.StateDir = dir
	if res, _ := h.do(policyOp("c1")); res == nil {
		t.Fatal("first run should answer a result")
	}
	again := newHarness(t) // a new agent process: empty memory, same state directory
	again.e.StateDir = dir
	if _, rej := again.do(policyOp("c1")); rej.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("want DUPLICATE after a restart, got %v", rej)
	}
	if res, _ := again.do(policyOp("c2")); res == nil {
		t.Fatal("another id runs")
	}
}

func TestBusyCancelAndResync(t *testing.T) {
	h := newHarness(t)
	h.f.AddContainer(composeContainer("wa10-app", "web", "exited", vol("wa10-app_data")).JSON())
	h.f.AddVolume(volJSON("wa10-app_data", nil))
	block := make(chan struct{})
	entered := make(chan struct{}, 4)
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		if s.req.Action == ActionProbe {
			return &HelperResult{Empty: map[string]bool{"/probe/0": true}}, nil
		}
		entered <- struct{}{}
		<-block
		return &HelperResult{}, nil
	}
	h.e.helper = func(ctx context.Context, _ *inventory.Container, s *svcSpec) (*HelperResult, error) {
		r, err := h.answer(s)
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return r, err
	}
	op := dataOp("c1", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_data", "wa10-app_data"))
	op.GetRestoreData().StackKey = "compose:wa10-app"
	op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()

	// The connection's sender fails after the operation is accepted: the result is kept.
	var lost bool
	send := func(f *agentv1.Frame) error {
		if f.GetOperationResult() != nil {
			lost = true
			return errors.New("connection closed")
		}
		return h.send(f)
	}
	connCtx, closeConn := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		h.e.Handle(connCtx, op, send)
		close(done)
	}()
	<-entered
	closeConn() // the restore goes on: it runs detached from the connection
	if got := h.e.Running(); got != "c1" {
		t.Fatalf("running = %q", got)
	}
	h.e.Handle(context.Background(), func() *agentv1.Operation {
		op := policyOp("c2")
		op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
		return op
	}(), send)
	h.fmu.Lock()
	rej := h.frames[len(h.frames)-1].GetOperationRejected()
	h.fmu.Unlock()
	if rej.GetOperationId() != "c2" || rej.GetReason() != agentv1.RejectReason_REJECT_REASON_BUSY {
		t.Fatalf("want BUSY, got %v", rej)
	}
	entries := h.e.ResyncEntries(nil)
	if len(entries) != 1 || entries[0].GetState() != "running" || entries[0].GetOperationId() != "c1" {
		t.Fatalf("resync while running: %v", entries)
	}
	h.e.Cancel("c1")
	close(block)
	<-done
	if !lost {
		t.Fatal("the result should have been tried on the closed connection")
	}
	entries = h.e.ResyncEntries(nil)
	if len(entries) != 1 || entries[0].GetState() != "finished" {
		t.Fatalf("resync after: %v", entries)
	}
	r := entries[0].GetRestoreResult()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED ||
		r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CANCELLED {
		t.Fatalf("result: %v", r)
	}
	if strings.Contains(r.String(), "test-only-repository-password") {
		t.Fatal("password in the journal entry")
	}
	// Reported again in every Resync of the retention window (no acknowledgement).
	if again := h.e.ResyncEntries(nil); len(again) != 1 {
		t.Fatalf("not reported again: %v", again)
	}
	h.e.Now = func() time.Time { return time.Now().Add(25 * time.Hour) }
	if later := h.e.ResyncEntries(nil); len(later) != 0 {
		t.Fatalf("kept beyond 24 h: %v", later)
	}
}

func TestTimeout(t *testing.T) {
	h := newHarness(t)
	h.f.AddContainer(composeContainer("wa10-app", "web", "exited", vol("wa10-app_data")).JSON())
	h.f.AddVolume(volJSON("wa10-app_data", nil))
	h.e.helper = func(ctx context.Context, _ *inventory.Container, s *svcSpec) (*HelperResult, error) {
		if s.req.Action == ActionProbe {
			return &HelperResult{Empty: map[string]bool{"/probe/0": true}}, nil
		}
		<-ctx.Done()
		return nil, ctx.Err()
	}
	op := dataOp("t1", "compose:wa10-app", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_data", "wa10-app_data"))
	op.GetRestoreData().TimeoutS = 1
	res, _ := h.do(op)
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT ||
		res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_TIMED_OUT {
		t.Fatalf("got %v", res)
	}
}

func TestRepositoryValidation(t *testing.T) {
	base := "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-000000000001/0193b8a0-0000-7000-8000-000000000002/"
	good := []string{base, strings.TrimSuffix(base, "/"), "rest:https://192.0.2.10:8443/repo/0193b8a0-0000-7000-8000-000000000001/0193b8a0-0000-7000-8000-000000000002/"}
	bad := []string{
		"", "https://central.example.test/repo/a/b/", "rest:http://central.example.test/repo/" + base[len(base)-74:],
		"rest:https://user:pw@central.example.test:8443/repo/0193b8a0-0000-7000-8000-000000000001/0193b8a0-0000-7000-8000-000000000002/",
		base + "?create=true", base + "x/", "rest:https://central.example.test:8443/repo/../0193b8a0-0000-7000-8000-000000000002/",
		"rest:https://central.example.test:8443/other/0193b8a0-0000-7000-8000-000000000001/0193b8a0-0000-7000-8000-000000000002/",
		"rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-000000000001/%2e%2e/",
	}
	for _, u := range good {
		if err := validRepository(&agentv1.RestoreRepository{Url: u, Password: "x"}); err != nil {
			t.Errorf("%s: %v", u, err)
		}
	}
	for _, u := range bad {
		if err := validRepository(&agentv1.RestoreRepository{Url: u, Password: "x"}); err == nil {
			t.Errorf("%s accepted", u)
		}
	}
	if validRepository(&agentv1.RestoreRepository{Url: base}) == nil {
		t.Error("missing password accepted")
	}
}

func TestBounded(t *testing.T) {
	if bounded(0, time.Minute, time.Hour) != time.Minute || bounded(30, time.Minute, time.Hour) != 30*time.Second ||
		bounded(99999, time.Minute, time.Hour) != time.Hour {
		t.Fatal("bounded")
	}
}

// After a reconnect (Resync with the new sender), Progress frames go to the new connection.
func TestProgressFollowsReconnect(t *testing.T) {
	e := &Executor{}
	var old, cur int
	r := &run{id: "x", e: e, send: func(*agentv1.Frame) error { old++; return errors.New("connection closed") }}
	e.latest = r.send
	r.progress("one", -1)
	e.ResyncEntries(func(*agentv1.Frame) error { cur++; return nil })
	r.progress("two", -1)
	if old != 1 || cur != 1 {
		t.Fatalf("old %d new %d", old, cur)
	}
}

// When the agent stops, the running restore is cancelled (not left writing), its result
// delivered and kept before Shutdown returns, and new operations are refused.
func TestShutdownCancelsRunning(t *testing.T) {
	h := newHarness(t)
	h.f.AddContainer(composeContainer("wa10-app", "web", "exited", vol("wa10-app_data")).JSON())
	h.f.AddVolume(volJSON("wa10-app_data", nil))
	entered := make(chan struct{}, 1)
	h.e.helper = func(ctx context.Context, _ *inventory.Container, s *svcSpec) (*HelperResult, error) {
		if s.req.Action != ActionRestore {
			return defaultAnswer(s)
		}
		entered <- struct{}{}
		<-ctx.Done()
		return nil, ctx.Err()
	}
	op := dataOp("s1", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_data", "wa10-app_data"))
	op.GetRestoreData().StackKey = "compose:wa10-app"
	op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
	done := make(chan struct{})
	go func() {
		h.e.Handle(context.Background(), op, h.send)
		close(done)
	}()
	<-entered
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	h.e.Shutdown(ctx)
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the operation did not end")
	}
	h.fmu.Lock()
	res := h.frames[len(h.frames)-1].GetOperationResult()
	h.fmu.Unlock()
	if res.GetOperationId() != "s1" || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED ||
		res.GetDetail() != "cancelled: agent_stopping" {
		t.Fatalf("result %v", res)
	}
	if e := h.e.ResyncEntries(nil); len(e) != 1 || e[0].GetState() != "finished" {
		t.Fatalf("kept %v", e)
	}
	_, rej := h.do(policyOp("s2"))
	if rej.GetReason() != agentv1.RejectReason_REJECT_REASON_BUSY {
		t.Fatalf("after shutdown: %v", rej)
	}
	h.e.Shutdown(ctx) // nothing running: returns at once
}
