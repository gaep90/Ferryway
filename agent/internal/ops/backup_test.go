package ops

import (
	"sync"
	"testing"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

type fakeLong struct {
	mu        sync.Mutex
	handled   []string
	cancelled []string
}

func (f *fakeLong) Handle(op *agentv1.Operation, send Sender) {
	f.mu.Lock()
	f.handled = append(f.handled, op.GetOperationId())
	f.mu.Unlock()
}

func (f *fakeLong) Cancel(id string) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.cancelled = append(f.cancelled, id)
	return id == "op-b"
}

func TestBackupRoutedToLongOperation(t *testing.T) {
	d, _, _ := newDispatcher()
	r := &recorder{}
	// No runner: the type is unknown to this agent.
	d.Handle(t.Context(), &agentv1.Operation{OperationId: "op-a", Type: TypeBackup, DeadlineUnixMs: t0.UnixMilli() + 1000}, r.send)
	rejected(t, r.all(), agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE)

	long := &fakeLong{}
	d.Backup = long
	// The delivery deadline is checked by the runner, not clamped here.
	d.Handle(t.Context(), &agentv1.Operation{OperationId: "op-b", Type: TypeBackup, DeadlineUnixMs: t0.UnixMilli() + 1000}, r.send)
	d.Cancel("op-b")
	d.Cancel("op-other")
	long.mu.Lock()
	defer long.mu.Unlock()
	if len(long.handled) != 1 || long.handled[0] != "op-b" || len(long.cancelled) != 2 {
		t.Fatalf("handled %v cancelled %v", long.handled, long.cancelled)
	}
	if len(r.all()) != 1 {
		t.Fatalf("dispatcher answered for the runner: %v", r.all())
	}
}
