package restore

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"testing"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/longslot"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Stack holds (stack.stop / stack.start), docs/dev/stage10-central-design.md. Invented
// names only ("wb10-…").

func withJournal(t *testing.T, h *harness) *backup.Journal {
	t.Helper()
	j, err := backup.OpenJournal(t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	h.e.Journal = j
	return j
}

func holdStack(h *harness) {
	web := composeContainer("wb10-app", "web", "running")
	db := composeContainer("wb10-app", "db", "running")
	db.Restart = "always"
	job := composeContainer("wb10-app", "job", "exited")
	job.Restart = "no"
	web.Labels["com.docker.compose.depends_on"] = "db:service_healthy:false"
	for _, c := range []dockerfake.Container{web, db, job} {
		h.f.AddContainer(c.JSON())
	}
}

func stopOp(id string, purpose agentv1.StackHoldPurpose) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeStackStop, TypedParams: &agentv1.Operation_StackStop{
		StackStop: &agentv1.StackStopParams{StackKey: "compose:wb10-app", Purpose: purpose, SetRestartPolicyNo: true}}}
}

func startOp(id, hold string, mode agentv1.StackStartMode, containers ...string) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeStackStart, TypedParams: &agentv1.Operation_StackStart{
		StackStart: &agentv1.StackStartParams{StackKey: "compose:wb10-app", Mode: mode, HoldOperationId: hold,
			RestoreRestartPolicy: true, Containers: containers, HealthTimeoutS: 1}}}
}

func TestStackStopAndHeldStart(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	res, rej := h.do(stopOp("stop-1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE))
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("stop: %v %v", res, rej)
	}
	r := res.GetStackStop()
	if !r.GetHeld() || r.GetFailure() != agentv1.StackFailure_STACK_FAILURE_NONE {
		t.Fatalf("result: %v", r)
	}
	// Reverse start order: web depends on db, so web stops first; the job was not running.
	if !slices.Equal(h.f.stopped, []string{"wb10-app-web-1", "wb10-app-db-1"}) {
		t.Fatalf("stopped: %v", h.f.stopped)
	}
	if !slices.Equal(r.GetAlreadyStopped(), []string{"wb10-app-job-1"}) {
		t.Fatalf("already stopped: %v", r.GetAlreadyStopped())
	}
	for id, p := range h.f.updates {
		if p.Name != container.RestartPolicyDisabled {
			t.Fatalf("policy of %s: %+v", id, p)
		}
	}
	if len(h.f.updates) != 3 {
		t.Fatalf("policies set: %d", len(h.f.updates))
	}
	// The hold is journaled, the stack held, a backup of it would be refused.
	en, err := j.Load("stop-1")
	if err != nil || en.Kind != TypeStackStop || en.State != journalHeld || holdOf(en).State != holdHeld {
		t.Fatalf("journal: %+v %v", en, err)
	}
	if !h.e.Held("compose:wb10-app") || h.e.Held("compose:wb10-other") {
		t.Fatal("held")
	}
	// A second stop of the same stack: HELD.
	res, _ = h.do(stopOp("stop-2", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE))
	if res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_HELD {
		t.Fatalf("second stop: %v", res)
	}
	// Resync reports the result and the hold.
	var hold *agentv1.StackHoldState
	for _, je := range h.e.ResyncEntries(nil) {
		if je.GetOperationId() == "stop-1" {
			hold = je.GetStackHold()
			if je.GetRestoreResult().GetStackStop() == nil {
				t.Fatalf("resync without the result: %v", je)
			}
		}
	}
	if hold == nil || hold.GetState() != holdHeld || hold.GetPurpose() != agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE {
		t.Fatalf("hold state: %v", hold)
	}

	res, _ = h.do(startOp("start-1", "stop-1", agentv1.StackStartMode_STACK_START_MODE_HELD))
	s := res.GetStackStart()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !s.GetHealthy() || !s.GetHoldReleased() {
		t.Fatalf("start: %v", res)
	}
	// Only what the hold stopped, in start order; the job stays as it was.
	if !slices.Equal(s.GetStarted(), []string{"wb10-app-db-1", "wb10-app-web-1"}) {
		t.Fatalf("started: %v", s.GetStarted())
	}
	if p := h.f.updates[dockerfake.ID("wb10-app-db-1")]; p.Name != "always" {
		t.Fatalf("db policy not put back: %+v", p)
	}
	if p := h.f.updates[dockerfake.ID("wb10-app-web-1")]; p.Name != "unless-stopped" {
		t.Fatalf("web policy not put back: %+v", p)
	}
	if h.e.Held("compose:wb10-app") {
		t.Fatal("still held")
	}
	// The released hold leaves the journal once the results are acknowledged.
	h.e.AckResult("stop-1")
	h.e.AckResult("start-1")
	if en, _ := j.Load("stop-1"); !en.Reported || en.State != journalFinished {
		t.Fatalf("after ack: %+v", en)
	}
}

func TestStackStartFallbacks(t *testing.T) {
	h := newHarness(t)
	holdStack(h)
	h.f.status["wb10-app-web-1"] = "exited"
	res, _ := h.do(startOp("s1", "unknown-hold", agentv1.StackStartMode_STACK_START_MODE_HELD))
	if res.GetStackStart().GetFailure() != agentv1.StackFailure_STACK_FAILURE_HOLD_NOT_FOUND || len(h.f.started) != 0 {
		t.Fatalf("hold not found: %v %v", res, h.f.started)
	}
	res, _ = h.do(startOp("s2", "unknown-hold", agentv1.StackStartMode_STACK_START_MODE_HELD, "wb10-app-web-1", "wb10-app-gone-1"))
	s := res.GetStackStart()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !slices.Equal(s.GetStarted(), []string{"wb10-app-web-1"}) ||
		!slices.Equal(s.GetMissing(), []string{"wb10-app-gone-1"}) {
		t.Fatalf("listed fallback: %v", res)
	}
	// CHECK changes nothing; a not healthy container fails NOT_HEALTHY.
	before := len(h.f.started)
	h.f.health["wb10-app-db-1"] = "unhealthy"
	res, _ = h.do(startOp("s3", "", agentv1.StackStartMode_STACK_START_MODE_CHECK))
	if res.GetStackStart().GetFailure() != agentv1.StackFailure_STACK_FAILURE_NOT_HEALTHY || len(h.f.started) != before {
		t.Fatalf("check: %v", res)
	}
	res, _ = h.do(&agentv1.Operation{OperationId: "s4", Type: TypeStackStart, TypedParams: &agentv1.Operation_StackStart{
		StackStart: &agentv1.StackStartParams{StackKey: "compose:wb10-none", Mode: agentv1.StackStartMode_STACK_START_MODE_CHECK}}})
	if res.GetStackStart().GetFailure() != agentv1.StackFailure_STACK_FAILURE_STACK_UNKNOWN {
		t.Fatalf("check unknown: %v", res)
	}
}

func TestStackStopUnknownAndFailure(t *testing.T) {
	h := newHarness(t)
	// Relocate with policy "no" and nothing there: success, nothing held (rollback gate).
	res, _ := h.do(stopOp("u1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED ||
		res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_STACK_UNKNOWN || res.GetStackStop().GetHeld() {
		t.Fatalf("relocate unknown: %v", res)
	}
	res, _ = h.do(stopOp("u2", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
		res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_STACK_UNKNOWN {
		t.Fatalf("in place unknown: %v", res)
	}
	// A stop error: what was stopped is started again, the policies put back, no hold.
	holdStack(h)
	h.f.stopErr["wb10-app-db-1"] = errors.New("engine: stop timed out")
	res, _ = h.do(stopOp("f1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_STOP {
		t.Fatalf("stop failure: %v", res)
	}
	if !slices.Contains(h.f.started, "wb10-app-web-1") || h.e.Held("compose:wb10-app") {
		t.Fatalf("not undone: started %v", h.f.started)
	}
	if p := h.f.updates[dockerfake.ID("wb10-app-db-1")]; p.Name != "always" {
		t.Fatalf("policy not put back: %+v", p)
	}
}

func TestHoldIdleTimeoutAndRelocate(t *testing.T) {
	h := newHarness(t)
	withJournal(t, h)
	holdStack(h)
	now := time.Now()
	h.e.Now = func() time.Time { return now }
	h.e.Slot = &longslot.Slot{}
	op := stopOp("i1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE)
	op.GetStackStop().HoldIdleTimeoutS = 60
	if res, _ := h.do(op); !res.GetStackStop().GetHeld() {
		t.Fatalf("stop: %v", res)
	}
	// A long operation running keeps the timer at zero.
	now = now.Add(2 * time.Minute)
	if !h.e.Slot.Acquire("busy") {
		t.Fatal("slot")
	}
	h.e.TickHolds(context.Background())
	if !h.e.Held("compose:wb10-app") {
		t.Fatal("released while a long operation runs")
	}
	h.e.Slot.Release("busy")
	h.e.TickHolds(context.Background()) // free now: the timer starts from here
	now = now.Add(30 * time.Second)
	h.e.TickHolds(context.Background())
	if !h.e.Held("compose:wb10-app") {
		t.Fatal("released before the idle timeout")
	}
	now = now.Add(31 * time.Second)
	h.e.TickHolds(context.Background())
	if h.e.Held("compose:wb10-app") {
		t.Fatal("not released after the idle timeout")
	}
	if !slices.Contains(h.f.started, "wb10-app-web-1") {
		t.Fatalf("not started: %v", h.f.started)
	}
	var state *agentv1.StackHoldState
	for _, je := range h.e.ResyncEntries(nil) {
		if je.GetOperationId() == "i1" {
			state = je.GetStackHold()
		}
	}
	if state.GetReleasedBy() != releasedByIdle || state.GetState() != holdReleased {
		t.Fatalf("hold state: %v", state)
	}

	// A relocate hold never restarts by itself.
	h.f.status["wb10-app-web-1"], h.f.status["wb10-app-db-1"] = "running", "running"
	rop := stopOp("r1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE)
	rop.DeadlineUnixMs = now.Add(time.Minute).UnixMilli()
	if res, _ := h.do(rop); !res.GetStackStop().GetHeld() {
		t.Fatalf("relocate stop: %v", res)
	}
	now = now.Add(48 * time.Hour)
	h.e.TickHolds(context.Background())
	if !h.e.Held("compose:wb10-app") {
		t.Fatal("relocate hold released by the timer")
	}
}

func TestHoldRecoveryAtAgentStart(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	if res, _ := h.do(stopOp("a1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE)); !res.GetStackStop().GetHeld() {
		t.Fatal("stop")
	}
	// The agent restarts: a new executor on the same journal.
	restarted := &Executor{API: h.f, Scanner: h.e.Scanner, Identity: h.e.Identity, Journal: j, Poll: time.Millisecond,
		Stability: time.Millisecond, helper: h.e.helper}
	restarted.recoverJournal()
	restarted.recoverHolds(context.Background())
	if restarted.Held("compose:wb10-app") {
		t.Fatal("in-place hold not released at agent start")
	}
	en, _ := j.Load("a1")
	if hr := holdOf(en); hr.ReleasedBy != releasedByAgentStart || !hr.Healthy {
		t.Fatalf("hold: %+v", hr)
	}

	// A relocate hold stays; a container started by hand is reported.
	h.f.status["wb10-app-web-1"], h.f.status["wb10-app-db-1"] = "running", "running"
	if res, _ := restarted.Handle2(h, stopOp("a2", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE)); !res.GetStackStop().GetHeld() {
		t.Fatalf("relocate stop: %v", res)
	}
	h.f.status["wb10-app-web-1"] = "running"
	again := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: j, Poll: time.Millisecond, Stability: time.Millisecond}
	again.recoverHolds(context.Background())
	if !again.Held("compose:wb10-app") {
		t.Fatal("relocate hold released at agent start")
	}
	_, hr := again.loadHold("a2")
	if !slices.Equal(hr.Running, []string{"wb10-app-web-1"}) {
		t.Fatalf("running by hand: %v", hr.Running)
	}
}

// Handle2 runs an operation on another executor with the harness's sender.
func (e *Executor) Handle2(h *harness, op *agentv1.Operation) (*agentv1.OperationResult, *agentv1.OperationRejected) {
	saved := h.e
	h.e = e
	defer func() { h.e = saved }()
	return h.do(op)
}

func TestRestoreResultsJournaled(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	h.f.AddVolume(dockerfake.Volume("wb10-vol", "local", nil, nil))
	res, _ := h.do(&agentv1.Operation{OperationId: "v1", Type: TypeVolumeCreate, TypedParams: &agentv1.Operation_RestoreVolumeCreate{
		RestoreVolumeCreate: &agentv1.RestoreVolumeCreateParams{Name: "wb10-new"}}})
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("volume: %v", res)
	}
	en, err := j.Load("v1")
	if err != nil || en.Kind != TypeVolumeCreate || en.State != journalFinished || en.Result == nil {
		t.Fatalf("entry: %+v %v", en, err)
	}
	// After an agent restart the result is still reported, and an operation left running
	// ends as interrupted.
	if err := j.Create(&backup.Entry{OperationID: "d1", Kind: TypeData, State: journalRunning}); err != nil {
		t.Fatal(err)
	}
	restarted := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: j}
	restarted.recoverJournal()
	got := map[string]*agentv1.JournalEntry{}
	for _, je := range restarted.ResyncEntries(nil) {
		got[je.GetOperationId()] = je
	}
	if got["v1"].GetRestoreResult().GetRestoreVolumeCreate() == nil || got["v1"].GetType() != TypeVolumeCreate {
		t.Fatalf("v1: %v", got["v1"])
	}
	if d := got["d1"]; d.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || d.GetDetail() != interruptedDetail ||
		d.GetRestoreResult().GetRestoreData() == nil {
		t.Fatalf("d1: %v", d)
	}
	restarted.AckResult("v1")
	for _, je := range restarted.ResyncEntries(nil) {
		if je.GetOperationId() == "v1" {
			t.Fatal("acknowledged result still in the resync")
		}
	}
}

func TestDataCheckWritesNothing(t *testing.T) {
	h := newHarness(t)
	h.f.AddContainer(composeContainer("wa10-app", "db", "running", vol("wa10-app_db")).JSON())
	h.f.AddVolume(volJSON("wa10-app_db", nil))
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		r, err := defaultAnswer(s)
		if s.req.Action == ActionProbe {
			for k := range r.Empty {
				r.Empty[k] = false // the volume holds data
			}
		}
		return r, err
	}
	op := &agentv1.Operation{OperationId: "c1", Type: TypeDataCheck, TypedParams: &agentv1.Operation_RestoreDataCheck{
		RestoreDataCheck: &agentv1.RestoreDataParams{Repository: repo(), SnapshotId: snap, StackKey: "compose:wa10-app", Items: []*agentv1.RestoreDataItem{
			item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-app_db"),
			item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_cache", "wa10-app_cache"),
		}}}}
	res, _ := h.do(op)
	r := res.GetRestoreDataCheck()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r == nil || len(r.GetItems()) != 2 {
		t.Fatalf("check: %v", res)
	}
	db, cache := r.GetItems()[0], r.GetItems()[1]
	// The running container of the stack is reported (it is stopped first), not refused;
	// the non-empty target is reported; a missing volume will be created.
	if !db.GetInUseByStack() || db.GetWasEmpty() || db.GetDone() {
		t.Fatalf("db item: %v", db)
	}
	if cache.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_MISSING || !cache.GetWasEmpty() {
		t.Fatalf("cache item: %v", cache)
	}
	if slices.Contains(h.actions(), ActionRestore) {
		t.Fatalf("the check wrote: %v", h.actions())
	}
}

func TestBindToVolume(t *testing.T) {
	h := newHarness(t)
	h.f.AddVolume(dockerfake.Volume("wb10-cfg-restore-20261211-1000", "local", nil, nil))
	res, _ := h.do(&agentv1.Operation{OperationId: "b1", Type: TypeData, TypedParams: &agentv1.Operation_RestoreData{
		RestoreData: &agentv1.RestoreDataParams{Repository: repo(), SnapshotId: snap, Items: []*agentv1.RestoreDataItem{
			item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME, "/srv/wb10-app/cfg", "wb10-cfg-restore-20261211-1000")}}}})
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("bind to volume: %v", res)
	}
	last := h.reqs[len(h.reqs)-1]
	if last.req.Action != ActionRestore || last.req.Source != "/data/binds/srv/wb10-app/cfg" || len(last.binds) != 0 ||
		last.mounts[0].Source != "wb10-cfg-restore-20261211-1000" {
		t.Fatalf("restore spec: %+v %+v", last, last.req)
	}
	_, rej := h.do(&agentv1.Operation{OperationId: "b2", Type: TypeData, TypedParams: &agentv1.Operation_RestoreData{
		RestoreData: &agentv1.RestoreDataParams{Repository: repo(), SnapshotId: snap, Items: []*agentv1.RestoreDataItem{
			item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME, "relative/path", "wb10-x")}}}})
	if rej.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
		t.Fatalf("validation: %v", rej)
	}
}

func TestRelocateHoldPruned(t *testing.T) {
	h := newHarness(t)
	withJournal(t, h)
	holdStack(h)
	now := time.Now()
	h.e.Now = func() time.Time { return now }
	h.e.Slot = &longslot.Slot{}
	if res, _ := h.do(stopOp("p1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE)); !res.GetStackStop().GetHeld() {
		t.Fatalf("stop: %v", res)
	}
	holdState := func() *agentv1.StackHoldState {
		for _, je := range h.e.ResyncEntries(nil) {
			if je.GetOperationId() == "p1" {
				return je.GetStackHold()
			}
		}
		return nil
	}
	// Started by hand on the node it left: recorded, the hold stays.
	h.f.status["wb10-app-web-1"] = "running"
	h.e.TickHolds(context.Background())
	if s := holdState(); !h.e.Held("compose:wb10-app") || !slices.Equal(s.GetRunning(), []string{"wb10-app-web-1"}) {
		t.Fatalf("running not recorded: %v", s)
	}
	// Some containers still there: the hold stays at the next daily check.
	h.f.InspectErr[dockerfake.ID("wb10-app-web-1")] = fmt.Errorf("gone: %w", cerrdefs.ErrNotFound)
	now = now.Add(25 * time.Hour)
	h.e.TickHolds(context.Background())
	if !h.e.Held("compose:wb10-app") {
		t.Fatal("pruned while containers remain")
	}
	// All removed (by hand or in Portainer): pruned at the next daily check, not before.
	for _, n := range []string{"wb10-app-db-1", "wb10-app-job-1"} {
		h.f.InspectErr[dockerfake.ID(n)] = fmt.Errorf("gone: %w", cerrdefs.ErrNotFound)
	}
	now = now.Add(time.Hour)
	h.e.TickHolds(context.Background())
	if !h.e.Held("compose:wb10-app") {
		t.Fatal("pruned before a day passed")
	}
	now = now.Add(24 * time.Hour)
	h.e.TickHolds(context.Background())
	if s := holdState(); h.e.Held("compose:wb10-app") || s.GetReleasedBy() != releasedByPruned || s.GetState() != holdReleased {
		t.Fatalf("not pruned: %v", s)
	}
}

func TestStackStopCancelled(t *testing.T) {
	h := newHarness(t)
	withJournal(t, h)
	holdStack(h)
	// Cancel arrives while the first container stops: the stop is undone.
	h.f.onStop = func(name string) {
		if name == "wb10-app-web-1" {
			h.e.Cancel("c1")
		}
	}
	res, _ := h.do(stopOp("c1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED ||
		res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_CANCELLED || res.GetStackStop().GetHeld() {
		t.Fatalf("cancelled stop: %v", res)
	}
	if slices.Contains(h.f.stopped, "wb10-app-db-1") {
		t.Fatalf("stopped after the cancel: %v", h.f.stopped)
	}
	if !slices.Contains(h.f.started, "wb10-app-web-1") || h.e.Held("compose:wb10-app") {
		t.Fatalf("not undone: started %v", h.f.started)
	}
	if p := h.f.updates[dockerfake.ID("wb10-app-db-1")]; p.Name != "always" {
		t.Fatalf("policy not put back: %+v", p)
	}
}

// A cancel that arrives while the last container stops undoes the stop as well: the answer is
// never "cancelled" with the stack left stopped and held, which nobody would start again.
func TestStackStopCancelledAtTheLastContainer(t *testing.T) {
	for _, purpose := range []agentv1.StackHoldPurpose{agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE,
		agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE} {
		h := newHarness(t)
		withJournal(t, h)
		holdStack(h)
		h.f.onStop = func(name string) {
			if name == "wb10-app-db-1" { // the last one: web depends on it
				h.e.Cancel("c1")
			}
		}
		res, _ := h.do(stopOp("c1", purpose))
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || res.GetStackStop().GetHeld() || h.e.Held("compose:wb10-app") {
			t.Fatalf("%v: got %v", purpose, res)
		}
		if !slices.Equal(h.f.started, []string{"wb10-app-db-1", "wb10-app-web-1"}) {
			t.Fatalf("%v: not undone: started %v", purpose, h.f.started)
		}
	}
	// A stop that ended is a success, also when a cancel came after its last step.
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	res := finishStack(ctx, TypeStackStop, &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackStop{
		StackStop: &agentv1.StackStopResult{Held: true}}}, nil, false)
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || res.GetStackStop().GetFailure() != agentv1.StackFailure_STACK_FAILURE_NONE {
		t.Fatalf("got %v", res)
	}
}

// The hold keeps the names of the volumes its containers mount: once they are gone (Portainer
// deletes the stack and its containers first) stack.remove still knows them as the stack's.
func TestHoldKeepsTheVolumes(t *testing.T) {
	h := newHarness(t)
	withJournal(t, h)
	c := composeContainer("wb10-app", "web", "running")
	c.Mounts = []dockerfake.Mount{{Type: "volume", Name: "wb10-ext", Destination: "/a"}, {Type: "bind", Source: "/srv/wb10", Destination: "/b"},
		{Type: "volume", Name: "wb10-app_data", Destination: "/c"}}
	h.f.AddContainer(c.JSON())
	if res, _ := h.do(stopOp("c1", relocate)); !res.GetStackStop().GetHeld() {
		t.Fatalf("stop: %v", res)
	}
	volumes := func() []string {
		info, _, _, ok := h.e.HoldRecord("compose:wb10-app", "c1")
		if !ok {
			t.Fatal("no hold")
		}
		return info.Volumes
	}
	if v := volumes(); !slices.Equal(v, []string{"wb10-app_data", "wb10-ext"}) {
		t.Fatalf("volumes %v", v)
	}
	// Recreated with another volume and stopped again: both are the stack's.
	h.f.RemoveContainer(dockerfake.ID(c.Name))
	c.ID, c.Mounts = dockerfake.ID(c.Name+"/new"), []dockerfake.Mount{{Type: "volume", Name: "wb10-new", Destination: "/a"}}
	h.f.AddContainer(c.JSON())
	h.f.status[c.Name] = "running"
	if res, _ := h.do(stopOp("c2", relocate)); res.GetStackStop().GetHoldOperationId() != "c1" {
		t.Fatalf("second stop: %v", res)
	}
	if v := volumes(); !slices.Equal(v, []string{"wb10-app_data", "wb10-ext", "wb10-new"}) {
		t.Fatalf("volumes %v", v)
	}
	if _, ok := h.e.RelocateHold("compose:wb10-app", "c2"); ok {
		t.Fatal("the second stop has a hold of its own")
	}
}
