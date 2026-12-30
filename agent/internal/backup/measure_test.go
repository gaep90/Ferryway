package backup

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func isMeasure(s *fakeService) bool { return s.spec.Cmd[len(s.spec.Cmd)-2] == measureCommand }

// measuring answers the measure with line and everything else as rs does.
func measuring(line string, rs restic) func(e *fakeEngine, s *fakeService) {
	return func(e *fakeEngine, s *fakeService) {
		if isMeasure(s) {
			s.out(line)
			e.exit(s, 0)
			return
		}
		rs.script(e, s)
	}
}

func checked(p *agentv1.BackupParams) { p.CheckDowntime, p.DowntimeLimitS = true, 1800 }

// 1 GB in 10 s: 100 MB per second.
const slowDisk = `,"complete":true,"read_bytes":1000000000,"read_ms":10000}`

func TestTooLongIsNotStopped(t *testing.T) {
	e := newFakeStack()
	e.script = measuring(`{"bytes":360000000000,"files":9`+slowDisk, restic{})
	h := newHarness(t, e)
	h.handle("op-1", twoPass(noParent, checked))
	br := h.result("op-1").GetBackup()
	if br.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_EXPECTED {
		t.Fatalf("result %v", br)
	}
	if br.GetExpectedDowntimeS() != 3600 || br.GetExpectedBytes() != 360_000_000_000 {
		t.Errorf("expected %d s, %d bytes", br.GetExpectedDowntimeS(), br.GetExpectedBytes())
	}
	if h.service(isHot) != nil {
		t.Error("copied before the answer")
	}
	h.untouched()
	h.noSecret()
}

// The weight known before the copy was a lower bound: the pass with the stack running tells
// the real one, and the stack is still not stopped.
func TestTooLongAfterTheFirstPass(t *testing.T) {
	e := newFakeStack()
	e.script = measuring(`{"bytes":1000,"files":1`+slowDisk, restic{hot: func(e *fakeEngine, s *fakeService) {
		s.out(`{"message_type":"summary","total_files_processed":4,"total_bytes_processed":360000000000,"data_added":7000,"total_duration":9000,"snapshot_id":"` + hotID + `"}`)
		e.exit(s, 0)
	}})
	h := newHarness(t, e)
	h.handle("op-1", twoPass(noParent, checked))
	br := h.result("op-1").GetBackup()
	if br.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_EXPECTED || br.GetExpectedDowntimeS() != 3600 {
		t.Fatalf("result %v", br)
	}
	if br.GetHotSnapshotId() != hotID {
		t.Error("the first pass is not reported")
	}
	h.untouched()
}

func TestMeasureNeverBlocksABackup(t *testing.T) {
	for name, c := range map[string]struct {
		line string
		p    *agentv1.BackupParams
		ask  bool
	}{
		"within the limit": {`{"bytes":1000000000,"files":9` + slowDisk, twoPass(noParent, checked), true},
		"no answer":        {`nothing`, twoPass(noParent, checked), true},
		"not asked for":    {`{"bytes":360000000000,"files":9` + slowDisk, twoPass(noParent), false},
		"has a parent":     {`{"bytes":360000000000,"files":9` + slowDisk, twoPass(checked), false},
	} {
		t.Run(name, func(t *testing.T) {
			e := newFakeStack()
			e.script = measuring(c.line, restic{})
			h := newHarness(t, e)
			h.handle("op-1", c.p)
			if r := h.result("op-1"); r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
				t.Fatalf("result %v", r)
			}
			if got := h.service(isMeasure) != nil; got != c.ask {
				t.Errorf("measured: %v", got)
			}
			h.allRunning()
		})
	}
}

func TestMeasureTree(t *testing.T) {
	root := t.TempDir()
	if err := os.MkdirAll(filepath.Join(root, "a/b"), 0o755); err != nil {
		t.Fatal(err)
	}
	for name, size := range map[string]int{"a/one": 3 << 20, "a/b/two": 5, "empty": 0} {
		if err := os.WriteFile(filepath.Join(root, name), make([]byte, size), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.Symlink("/etc/passwd", filepath.Join(root, "link")); err != nil {
		t.Fatal(err)
	}
	m := measureTree(root, time.Minute, time.Minute)
	if m.Files != 3 || m.Bytes != 3<<20+5 || !m.Complete || m.ReadBytes != m.Bytes || m.ReadMs < 1 {
		t.Errorf("%+v", m)
	}
	if d := (&Measure{ReadBytes: 100, ReadMs: 1000}).expected(6000); d != time.Minute {
		t.Errorf("expected %s", d)
	}
}
