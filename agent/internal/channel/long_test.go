package channel

import (
	"sync"
	"testing"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// fakeLong records the journal hooks of the long operations.
type fakeLong struct {
	mu           sync.Mutex
	connected    int
	disconnected int
	logAcks      map[string]uint64
	ackedResults []string
	ackedLogs    map[string]uint64
}

func (f *fakeLong) ResyncEntries() []*agentv1.JournalEntry {
	return []*agentv1.JournalEntry{{OperationId: "op-j", Type: "backup", State: "finished",
		Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED,
		Backup:  &agentv1.BackupResult{Failure: agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED}}}
}

func (f *fakeLong) Connected(send func(*agentv1.Frame) error, logAcks map[string]uint64) {
	f.mu.Lock()
	f.connected++
	f.logAcks = logAcks
	f.mu.Unlock()
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationResult{OperationResult: &agentv1.OperationResult{OperationId: "op-j"}}})
}

func (f *fakeLong) Disconnected() {
	f.mu.Lock()
	f.disconnected++
	f.mu.Unlock()
}

func (f *fakeLong) AckResult(id string) {
	f.mu.Lock()
	f.ackedResults = append(f.ackedResults, id)
	f.mu.Unlock()
}

func (f *fakeLong) AckLogs(id string, seq uint64) {
	f.mu.Lock()
	f.ackedLogs[id] = seq
	f.mu.Unlock()
}

func (f *fakeLong) CurrentOperation() string { return "op-j" }

func TestLongOperationsHooks(t *testing.T) {
	done, finish := doneOnce()
	long := &fakeLong{ackedLogs: map[string]uint64{}}
	var resync, heartbeat, result *agentv1.Frame
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), func(i int, p *peer) {
		if i > 0 {
			finish()
			return
		}
		p.read() // Hello
		p.write(&agentv1.Frame{Body: &agentv1.Frame_Welcome{Welcome: &agentv1.Welcome{ProtocolVersion: 1,
			CentralTimeUnixMs: time.Now().UnixMilli(), LogAcks: map[string]uint64{"op-j": 7}}}})
		resync = p.readUntil(func(f *agentv1.Frame) bool { return f.GetResync() != nil })
		result = p.readUntil(func(f *agentv1.Frame) bool { return f.GetOperationResult() != nil })
		heartbeat = p.readUntil(func(f *agentv1.Frame) bool { return f.GetHeartbeat() != nil })
		p.write(&agentv1.Frame{Body: &agentv1.Frame_LogAck{LogAck: &agentv1.LogAck{OperationId: "op-j", Seq: 9}}})
		p.write(&agentv1.Frame{Body: &agentv1.Frame_BackupResultAck{BackupResultAck: &agentv1.BackupResultAck{OperationId: "op-j"}}})
		time.Sleep(50 * time.Millisecond)
		p.refuse(agentv1.RefusedReason_REFUSED_REASON_SUPERSEDED)
	})
	c := fc.client(nil)
	c.o.Long = long
	runUntil(t, c, done)
	if e := resync.GetResync().GetEntries(); len(e) != 1 || e[0].GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED {
		t.Fatalf("resync %v", resync)
	}
	if result.GetOperationResult().GetOperationId() != "op-j" || heartbeat.GetHeartbeat().GetCurrentOperationId() != "op-j" {
		t.Fatalf("result %v heartbeat %v", result, heartbeat)
	}
	long.mu.Lock()
	defer long.mu.Unlock()
	if long.connected < 1 || long.disconnected < 1 || long.logAcks["op-j"] != 7 || long.ackedLogs["op-j"] != 9 ||
		len(long.ackedResults) != 1 {
		t.Fatalf("hooks %+v", long)
	}
}
