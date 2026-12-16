package ops

import (
	"context"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"slices"
	"sync"
	"testing"
	"time"

	"ferryway/agent/internal/definition"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

type recorder struct {
	mu     sync.Mutex
	frames []*agentv1.Frame
}

func (r *recorder) send(f *agentv1.Frame) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.frames = append(r.frames, f)
	return nil
}

func (r *recorder) all() []*agentv1.Frame {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]*agentv1.Frame(nil), r.frames...)
}

type fakeCollector struct {
	block chan struct{} // when set, Collect waits for it or ctx
	calls int
	mu    sync.Mutex
}

func (f *fakeCollector) Collect(ctx context.Context) (*inventory.Result, error) {
	f.mu.Lock()
	f.calls++
	f.mu.Unlock()
	if f.block != nil {
		select {
		case <-f.block:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return &inventory.Result{TakenAt: time.UnixMilli(1), Host: &agentv1.InventoryHost{ApiVersion: "1.48"},
		Stacks: []*agentv1.InvStack{{Key: "container:fw-single"}}}, nil
}

type fakeDefs struct {
	known    map[string]bool
	readErr  error
	resolved int
}

func (f *fakeDefs) Resolve(_ context.Context, key string) (*inventory.Scan, *inventory.Stack, error) {
	f.resolved++
	if !f.known[key] {
		return nil, nil, definition.ErrUnknownStack
	}
	return &inventory.Scan{}, &inventory.Stack{Key: key}, nil
}

func (f *fakeDefs) Read(_ context.Context, _ string, _ *inventory.Scan, st *inventory.Stack, readFiles bool) (*agentv1.DefinitionResult, error) {
	if f.readErr != nil {
		return nil, f.readErr
	}
	d := agentv1.DefinitionDrift_DEFINITION_DRIFT_NONE
	if !readFiles {
		d = agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE
	}
	return &agentv1.DefinitionResult{StackKey: st.Key, Drift: d}, nil
}

var t0 = time.UnixMilli(1_800_000_000_000)

func newDispatcher() (*Dispatcher, *fakeCollector, *fakeDefs) {
	c := &fakeCollector{}
	d := &fakeDefs{known: map[string]bool{"compose:fw-app": true, "container:fw-single": true}}
	return &Dispatcher{Inventory: c, Definitions: d, Log: slog.New(slog.NewTextHandler(io.Discard, nil)),
		Now: func() time.Time { return t0 }}, c, d
}

func invOp(id string) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeInventory, DeadlineUnixMs: t0.Add(time.Minute).UnixMilli(),
		TypedParams: &agentv1.Operation_Inventory{Inventory: &agentv1.InventoryParams{}}}
}

func defOp(id, key string, files bool) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeDefinitionRead, DeadlineUnixMs: t0.Add(time.Minute).UnixMilli(),
		TypedParams: &agentv1.Operation_ReadDefinition{ReadDefinition: &agentv1.ReadDefinitionParams{StackKey: key, ReadComposeFiles: files}}}
}

func rejected(t *testing.T, frames []*agentv1.Frame, want agentv1.RejectReason) {
	t.Helper()
	if len(frames) != 1 || frames[0].GetOperationRejected().GetReason() != want {
		t.Fatalf("want %v, got %v", want, frames)
	}
}

func TestInventoryOperation(t *testing.T) {
	d, _, _ := newDispatcher()
	r := &recorder{}
	d.Handle(context.Background(), invOp("op-1"), r.send)
	f := r.all()
	if len(f) != 3 || f[0].GetOperationAccepted().GetOperationId() != "op-1" {
		t.Fatalf("frames %v", f)
	}
	inv := f[1].GetInventory()
	if inv.GetOperationId() != "op-1" || inv.GetChunkCount() != 1 || inv.GetHost().GetApiVersion() != "1.48" {
		t.Fatalf("inventory %v", inv)
	}
	res := f[2].GetOperationResult()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || res.GetInventory().GetInventoryId() != inv.GetInventoryId() ||
		res.GetInventory().GetChunkCount() != 1 {
		t.Fatalf("result %v", res)
	}

	// Executed once.
	r = &recorder{}
	d.Handle(context.Background(), invOp("op-1"), r.send)
	rejected(t, r.all(), agentv1.RejectReason_REJECT_REASON_DUPLICATE)
}

func TestValidation(t *testing.T) {
	d, c, defs := newDispatcher()
	cases := []struct {
		op   *agentv1.Operation
		want agentv1.RejectReason
	}{
		{&agentv1.Operation{OperationId: "", Type: TypeInventory}, agentv1.RejectReason_REJECT_REASON_INVALID},
		{&agentv1.Operation{OperationId: "op-x", Type: "backup", DeadlineUnixMs: t0.Add(time.Minute).UnixMilli()}, agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE},
		{&agentv1.Operation{OperationId: "op-x", Type: TypeInventory, DeadlineUnixMs: t0.Add(time.Minute).UnixMilli()}, agentv1.RejectReason_REJECT_REASON_INVALID},
		{&agentv1.Operation{OperationId: "op-x", Type: TypeDefinitionRead, DeadlineUnixMs: t0.Add(time.Minute).UnixMilli(),
			TypedParams: &agentv1.Operation_Inventory{Inventory: &agentv1.InventoryParams{}}}, agentv1.RejectReason_REJECT_REASON_INVALID},
		{defOp("op-x", "/etc/passwd", true), agentv1.RejectReason_REJECT_REASON_INVALID},
		{defOp("op-x", "compose:../x", true), agentv1.RejectReason_REJECT_REASON_INVALID},
		{defOp("op-x", "volume:fw-v", true), agentv1.RejectReason_REJECT_REASON_INVALID},
		{func() *agentv1.Operation { o := invOp("op-x"); o.DeadlineUnixMs = 0; return o }(), agentv1.RejectReason_REJECT_REASON_INVALID},
		{func() *agentv1.Operation { o := invOp("op-x"); o.DeadlineUnixMs = t0.UnixMilli(); return o }(), agentv1.RejectReason_REJECT_REASON_EXPIRED},
	}
	for i, tc := range cases {
		r := &recorder{}
		d.Handle(context.Background(), tc.op, r.send)
		if f := r.all(); len(f) != 1 || f[0].GetOperationRejected().GetReason() != tc.want {
			t.Fatalf("case %d: want %v, got %v", i, tc.want, f)
		}
	}
	if c.calls != 0 || defs.resolved != 0 {
		t.Fatal("rejected operations must not touch Docker")
	}
}

func TestDefinitionRead(t *testing.T) {
	d, _, defs := newDispatcher()
	r := &recorder{}
	d.Handle(context.Background(), defOp("op-2", "container:fw-single", false), r.send)
	f := r.all()
	if len(f) != 2 || f[1].GetOperationResult().GetDefinition().GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE {
		t.Fatalf("frames %v", f)
	}

	// Unknown stack: rejected INVALID, and the id stays usable.
	r = &recorder{}
	d.Handle(context.Background(), defOp("op-3", "compose:fw-new", true), r.send)
	rejected(t, r.all(), agentv1.RejectReason_REJECT_REASON_INVALID)
	defs.known["compose:fw-new"] = true
	r = &recorder{}
	d.Handle(context.Background(), defOp("op-3", "compose:fw-new", true), r.send)
	if f := r.all(); len(f) != 2 || f[1].GetOperationResult().GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("frames %v", f)
	}

	// Too large: FAILED with the safe detail.
	defs.readErr = &definition.TooLargeError{What: "/srv/fw-app/compose.yaml"}
	r = &recorder{}
	d.Handle(context.Background(), defOp("op-4", "compose:fw-app", true), r.send)
	res := r.all()[1].GetOperationResult()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || res.GetDetail() != "definition_too_large: /srv/fw-app/compose.yaml" || res.GetDefinition() != nil {
		t.Fatalf("result %v", res)
	}
}

func TestBusyTimeoutCancel(t *testing.T) {
	d, c, _ := newDispatcher()
	d.Now = time.Now
	c.block = make(chan struct{})
	op := func(id string, deadline time.Duration) *agentv1.Operation {
		o := invOp(id)
		o.DeadlineUnixMs = time.Now().Add(deadline).UnixMilli()
		return o
	}
	r1, r2, r3 := &recorder{}, &recorder{}, &recorder{}
	var wg sync.WaitGroup
	wg.Add(2)
	go func() { defer wg.Done(); d.Handle(context.Background(), op("op-a", time.Minute), r1.send) }()
	go func() { defer wg.Done(); d.Handle(context.Background(), op("op-b", 150*time.Millisecond), r2.send) }()
	waitFor(t, func() bool { return len(r1.all()) == 1 && len(r2.all()) == 1 })

	d.Handle(context.Background(), op("op-c", time.Minute), r3.send)
	rejected(t, r3.all(), agentv1.RejectReason_REJECT_REASON_BUSY)

	// Unsolicited inventory is skipped while both slots are taken.
	rp := &recorder{}
	d.PushInventory(context.Background(), rp.send)
	if len(rp.all()) != 0 {
		t.Fatal("push while busy")
	}

	d.Cancel("op-a")
	wg.Wait()
	if got := r1.all()[1].GetOperationResult().GetOutcome(); got != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED {
		t.Fatalf("op-a %v", got)
	}
	if got := r2.all()[1].GetOperationResult().GetOutcome(); got != agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT {
		t.Fatalf("op-b %v", got)
	}

	// A BUSY id was never executed: the retry is accepted.
	close(c.block)
	r3 = &recorder{}
	d.Handle(context.Background(), op("op-c", time.Minute), r3.send)
	if f := r3.all(); len(f) != 3 {
		t.Fatalf("retry %v", f)
	}

	// Unsolicited inventory: Inventory frames with an empty operation id, no result.
	rp = &recorder{}
	d.PushInventory(context.Background(), rp.send)
	if f := rp.all(); len(f) != 1 || f[0].GetInventory() == nil || f[0].GetInventory().GetOperationId() != "" {
		t.Fatalf("push %v", f)
	}
}

func TestConnectionClosedAbandonsResult(t *testing.T) {
	d, c, _ := newDispatcher()
	d.Now = time.Now
	c.block = make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	r := &recorder{}
	done := make(chan struct{})
	go func() {
		defer close(done)
		o := invOp("op-z")
		o.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
		d.Handle(ctx, o, r.send)
	}()
	waitFor(t, func() bool { return len(r.all()) == 1 })
	cancel()
	<-done
	if len(r.all()) != 1 {
		t.Fatalf("frames after close %v", r.all())
	}
}

func TestRememberedIDsBounded(t *testing.T) {
	d, _, _ := newDispatcher()
	for i := range DefaultRememberedIDs + 5 {
		d.Handle(context.Background(), invOp(fmt.Sprintf("op-%d", i)), (&recorder{}).send)
	}
	if len(d.order) != DefaultRememberedIDs || len(d.accepted) != DefaultRememberedIDs || d.fast != 0 {
		t.Fatalf("order %d accepted %d fast %d", len(d.order), len(d.accepted), d.fast)
	}
	r := &recorder{}
	d.Handle(context.Background(), invOp("op-0"), r.send) // forgotten: oldest
	if len(r.all()) != 3 {
		t.Fatal("oldest id not forgotten")
	}
}

func TestDetail(t *testing.T) {
	if Detail(errors.New("line one\nline two")) != "line one" {
		t.Fatal("first line")
	}
	long := Detail(errors.New(string(make([]byte, 500))))
	if len(long) > maxDetailLen+3 {
		t.Fatal("bounded")
	}
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal("condition not met")
		}
		time.Sleep(5 * time.Millisecond)
	}
}

type fakeBackup struct{ handled []string }

func (f *fakeBackup) Handle(op *agentv1.Operation, _ Sender) {
	f.handled = append(f.handled, op.GetType())
}
func (f *fakeBackup) Cancel(string) bool { return false }

type fakeTyped struct{ LongOps }

func (fakeTyped) Types() []string { return []string{"restore.data", "stack.remove", "migration.check"} }

// Phase 2: migration.copy goes to the backup executor; the announced types are the wired ones.
func TestMigrationCopyRoutingAndTypes(t *testing.T) {
	d, _, _ := newDispatcher()
	if got := d.OperationTypes(); !slices.Equal(got, []string{"definition.read", "inventory"}) {
		t.Fatalf("types without executors %v", got)
	}
	long := &fakeBackup{}
	d.Backup = long
	d.Restore = fakeTyped{}
	d.Handle(context.Background(), &agentv1.Operation{OperationId: "m1", Type: TypeMigrationCopy}, (&recorder{}).send)
	if !slices.Equal(long.handled, []string{TypeMigrationCopy}) {
		t.Fatalf("handled %v", long.handled)
	}
	want := []string{"backup", "definition.read", "inventory", "migration.check", "migration.copy", "restore.data", "stack.remove"}
	if got := d.OperationTypes(); !slices.Equal(got, want) {
		t.Fatalf("types %v", got)
	}
}
