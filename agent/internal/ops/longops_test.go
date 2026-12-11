package ops

import (
	"context"
	"strings"
	"testing"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// fakeRestore records what the dispatcher hands to the long-operation runner.
type fakeRestore struct {
	handled   []string
	cancelled []string
	resync    int
}

func (f *fakeRestore) Handles(t string) bool { return strings.HasPrefix(t, "restore.") }
func (f *fakeRestore) Handle(_ context.Context, op *agentv1.Operation, _ Sender) {
	f.handled = append(f.handled, op.GetOperationId())
}
func (f *fakeRestore) Cancel(id string) { f.cancelled = append(f.cancelled, id) }
func (f *fakeRestore) Running() string  { return "r1" }
func (f *fakeRestore) ResyncEntries(Sender) []*agentv1.JournalEntry {
	f.resync++
	return []*agentv1.JournalEntry{{OperationId: "r1", State: "running"}}
}

func TestLongOpsHook(t *testing.T) {
	d, _, _ := newDispatcher()
	if d.ResyncEntries(nil) != nil {
		t.Fatal("no long runner: no entries")
	}
	long := &fakeRestore{}
	d.Restore = long
	rec := &recorder{}
	deadline := time.Now().Add(time.Minute).UnixMilli()
	d.Handle(context.Background(), &agentv1.Operation{OperationId: "r1", Type: "restore.data", DeadlineUnixMs: deadline}, rec.send)
	d.Handle(context.Background(), &agentv1.Operation{OperationId: "", Type: "restore.data", DeadlineUnixMs: deadline}, rec.send)
	if len(long.handled) != 1 || long.handled[0] != "r1" {
		t.Fatalf("handled: %v", long.handled)
	}
	if fr := rec.all(); len(fr) != 1 || fr[0].GetOperationRejected().GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
		t.Fatalf("an empty id is refused before the hook: %v", fr)
	}
	d.Cancel("r1")
	if len(long.cancelled) != 1 {
		t.Fatal("cancel not forwarded")
	}
	if d.CurrentOperation() != "r1" {
		t.Fatal("current operation not reported")
	}
	if e := d.ResyncEntries(nil); len(e) != 1 || long.resync != 1 {
		t.Fatalf("resync: %v", e)
	}
	// Other types still go to the fast reads.
	d.Handle(context.Background(), &agentv1.Operation{OperationId: "x", Type: "backup", DeadlineUnixMs: deadline}, rec.send)
	if fr := rec.all(); fr[len(fr)-1].GetOperationRejected().GetReason() != agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE {
		t.Fatalf("got %v", fr[len(fr)-1])
	}
}
