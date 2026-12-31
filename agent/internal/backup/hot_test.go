package backup

import (
	"slices"
	"strings"
	"testing"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

const hotID = "bb1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f9"

// restic answers each kind of service container; nil fields take a quiet success.
type restic struct {
	hot, cold func(e *fakeEngine, s *fakeService)
	diff      []string
	ls        map[string][]string // snapshot id -> lines
	diffExit  int
}

func verb(s *fakeService) string {
	args := s.spec.Cmd
	i := slices.Index(args, "--repo")
	return args[i+2]
}

func isHot(s *fakeService) bool {
	return verb(s) == "backup" && strings.Contains(strings.Join(s.spec.Cmd, " "), "fw-kind=hot")
}

func (rs restic) script(e *fakeEngine, s *fakeService) {
	switch {
	case isProbe(s):
		okScript(e, s)
	case verb(s) == "diff":
		s.out(rs.diff...)
		e.exit(s, rs.diffExit)
	case verb(s) == "ls":
		s.out(rs.ls[s.spec.Cmd[len(s.spec.Cmd)-1]]...)
		e.exit(s, 0)
	case isHot(s):
		if rs.hot != nil {
			rs.hot(e, s)
			return
		}
		s.out(`{"message_type":"summary","files_new":4,"total_files_processed":4,"total_bytes_processed":8000,"data_added":7000,"total_duration":4,"snapshot_id":"` + hotID + `"}`)
		e.exit(s, 0)
	default:
		if rs.cold != nil {
			rs.cold(e, s)
			return
		}
		okScript(e, s)
	}
}

func twoPass(mut ...func(*agentv1.BackupParams)) *agentv1.BackupParams {
	return params(append([]func(*agentv1.BackupParams){func(p *agentv1.BackupParams) { p.HotLimitS = 3600 }}, mut...)...)
}

func noParent(p *agentv1.BackupParams) { p.ParentSnapshotId = "" }

func (h *harness) service(match func(*fakeService) bool) *fakeService {
	h.e.mu.Lock()
	defer h.e.mu.Unlock()
	for _, s := range h.e.services {
		if match(s) {
			return s
		}
	}
	return nil
}

func isCold(s *fakeService) bool { return !isProbe(s) && verb(s) == "backup" && !isHot(s) }

func parentOf(s *fakeService) string {
	if i := slices.Index(s.spec.Cmd, "--parent"); i >= 0 {
		return s.spec.Cmd[i+1]
	}
	return ""
}

func (h *harness) untouched() {
	h.t.Helper()
	if c := filter(h.e.Calls(), "stop:", "start:"); len(c) != 0 {
		h.t.Errorf("the stack was touched: %v", c)
	}
}

func TestTwoPasses(t *testing.T) {
	e := newFakeStack()
	hotSawRunning := false
	e.script = restic{hot: func(e *fakeEngine, s *fakeService) {
		hotSawRunning = e.running("wa6-demo-db-1") && e.running("wa6-demo-app-1")
		restic{}.script(e, s)
	}}.script
	h := newHarness(t, e)
	h.handle("op-1", twoPass())
	r := h.result("op-1")
	br := r.GetBackup()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || br.GetSnapshotId() != snapID {
		t.Fatalf("result %v", r)
	}
	hot, cold := h.service(isHot), h.service(isCold)
	if hot == nil || !hotSawRunning {
		t.Fatal("no first pass with the stack running")
	}
	if !slices.Contains(hot.spec.Cmd, "--force") || parentOf(hot) != "" {
		t.Errorf("the first pass must read every file: %v", hot.spec.Cmd)
	}
	if strings.Contains(strings.Join(hot.spec.Cmd, " "), "fw-kind=data") {
		t.Errorf("the first pass is tagged as a backup: %v", hot.spec.Cmd)
	}
	if parentOf(cold) != parentID || slices.Contains(cold.spec.Cmd, "--force") {
		t.Errorf("second pass %v", cold.spec.Cmd)
	}
	if br.GetHotSnapshotId() != hotID || br.GetHotSummary().GetTotalBytesProcessed() != 8000 || br.GetFullCheckReason() != "" {
		t.Errorf("first pass not reported: %v", br)
	}
	var steps []string
	for _, s := range br.GetSteps() {
		if s.GetState() == StepDone {
			steps = append(steps, s.GetStep())
		}
	}
	if got := strings.Join(steps, " "); got != "prepare hot stop copy start health" {
		t.Errorf("steps %q", got)
	}
	h.allRunning()
	h.noSecret()
}

func TestUploadLimit(t *testing.T) {
	e := newFakeStack()
	e.script = restic{}.script
	h := newHarness(t, e)
	h.handle("op-1", twoPass(func(p *agentv1.BackupParams) { p.LimitUploadKib = 1220 }))
	h.result("op-1")
	for _, s := range []*fakeService{h.service(isHot), h.service(isCold)} {
		if i := slices.Index(s.spec.Cmd, "--limit-upload"); i < 0 || s.spec.Cmd[i+1] != "1220" {
			t.Errorf("no limit in %v", s.spec.Cmd)
		}
	}
}

// The hot snapshot is never a parent: a file written through a memory map keeps its
// date, and restic would skip it (proved with 0.20.0).
func TestSecondPassReference(t *testing.T) {
	const f = `/data/volumes/wa6-demo-data/x`
	node := func(ctime string) string {
		return `{"message_type":"node","type":"file","path":"` + f + `","size":10,"mtime":"2026-12-01T10:00:00Z","ctime":"` + ctime + `","inode":7}`
	}
	changed := []string{`{"message_type":"change","path":"` + f + `","modifier":"M"}`, `{"message_type":"statistics"}`}
	same := map[string][]string{parentID: {node("2026-12-01T10:00:00Z")}, hotID: {node("2026-12-01T10:00:00Z")}}
	moved := map[string][]string{parentID: {node("2026-12-01T10:00:00Z")}, hotID: {node("2026-12-02T10:00:00Z")}}
	option := func(p *agentv1.BackupParams) { p.FullCheck = true }
	oneCopy := func(p *agentv1.BackupParams) { p.HotLimitS = 0 }
	for name, c := range map[string]struct {
		rs     restic
		p      *agentv1.BackupParams
		reason string
	}{
		"touched files only":       {restic{diff: changed, ls: moved}, twoPass(), ""},
		"first copy":               {restic{}, twoPass(noParent), "first_copy"},
		"first copy, one pass":     {restic{}, params(noParent, oneCopy), "first_copy"},
		"safety option":            {restic{}, twoPass(option), "option"},
		"changed without a sign":   {restic{diff: changed, ls: same}, twoPass(), "hidden_change"},
		"comparison failed":        {restic{diffExit: 1}, twoPass(), "check_failed"},
		"comparison not explained": {restic{diff: changed}, twoPass(), "check_failed"},
	} {
		t.Run(name, func(t *testing.T) {
			e := newFakeStack()
			e.script = c.rs.script
			h := newHarness(t, e)
			h.handle("op-1", c.p)
			r := h.result("op-1")
			cold := h.service(isCold)
			if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || cold == nil {
				t.Fatalf("result %v", r)
			}
			wantParent := parentID
			if c.reason != "" {
				wantParent = ""
			}
			if parentOf(cold) != wantParent || slices.Contains(cold.spec.Cmd, "--force") != (c.reason != "") {
				t.Errorf("second pass %v", cold.spec.Cmd)
			}
			if got := r.GetBackup().GetFullCheckReason(); got != c.reason {
				t.Errorf("reason %q, want %q", got, c.reason)
			}
		})
	}
}

func TestFirstPassFailureLeavesTheStackAlone(t *testing.T) {
	e := newFakeStack()
	e.script = restic{hot: func(e *fakeEngine, s *fakeService) {
		s.errLine(`{"message_type":"exit_error","code":1,"message":"Fatal: no space"}`)
		e.exit(s, 1)
	}}.script
	h := newHarness(t, e)
	h.handle("op-1", twoPass())
	r := h.result("op-1")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_HOT_PASS {
		t.Fatalf("result %v", r)
	}
	if r.GetBackup().GetStackTouched() || r.GetBackup().GetSnapshotId() != "" {
		t.Errorf("result %v", r)
	}
	last := map[string]string{}
	for _, s := range r.GetBackup().GetSteps() {
		last[s.GetStep()] = s.GetState()
	}
	if last[StepPrepare] != StepDone || last[StepHot] != StepFailed || last[StepStop] != StepSkipped {
		t.Errorf("steps %v", last)
	}
	h.untouched()
}

// Files that vanish or cannot be read while the stack runs are normal: they say nothing
// about the real copy.
func TestFirstPassUnreadableFilesAreNotTheCopys(t *testing.T) {
	e := newFakeStack()
	e.script = restic{hot: func(e *fakeEngine, s *fakeService) {
		s.errLine(`{"message_type":"error","error":{"message":"gone"},"during":"archival","item":"/data/volumes/wa6-demo-data/tmp"}`)
		s.out(`{"message_type":"summary","snapshot_id":"` + hotID + `"}`)
		e.exit(s, ExitIncomplete)
	}}.script
	h := newHarness(t, e)
	h.handle("op-1", twoPass())
	br := h.result("op-1").GetBackup()
	if !br.GetComplete() || br.GetUnreadableCount() != 0 || len(br.GetUnreadable()) != 0 || br.GetSnapshotId() != snapID {
		t.Errorf("result %v", br)
	}
}

func TestFirstPassDoesNotUseTheDowntimeLimit(t *testing.T) {
	e := newFakeStack()
	e.script = restic{hot: func(e *fakeEngine, s *fakeService) {
		time.Sleep(1300 * time.Millisecond)
		restic{}.script(e, s)
	}}.script
	h := newHarness(t, e)
	h.handle("op-1", twoPass(func(p *agentv1.BackupParams) { p.DowntimeLimitS = 1 }))
	r := h.result("op-1")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetBackup().GetDowntimeMs() > 1000 {
		t.Fatalf("result %v", r)
	}
}

func TestFirstPassInterrupted(t *testing.T) {
	block := func(e *fakeEngine, s *fakeService) { blockingScript(false)(e, s) }
	t.Run("cancel", func(t *testing.T) {
		e := newFakeStack()
		e.script = restic{hot: block}.script
		h := newHarness(t, e)
		h.handle("op-1", twoPass())
		h.waitService(isHot)
		h.ex.Cancel("op-1")
		if r := h.result("op-1"); r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED {
			t.Fatalf("result %v", r)
		}
		h.untouched()
	})
	t.Run("destination away", func(t *testing.T) {
		e := newFakeStack()
		e.script = restic{hot: blockingScript(false, "Load(<config/>, 0, 0) returned error, retrying after 1s: timeout")}.script
		h := newHarness(t, e)
		h.handle("op-1", twoPass(func(p *agentv1.BackupParams) { p.RepositoryUnreachableGraceS = 1 }))
		// The code of the check before the stop: its text says nothing was stopped.
		if f := h.result("op-1").GetBackup().GetFailure(); f != agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_UNREACHABLE {
			t.Fatalf("failure %v", f)
		}
		h.untouched()
	})
	t.Run("limit", func(t *testing.T) {
		e := newFakeStack()
		e.script = restic{hot: block}.script
		h := newHarness(t, e)
		h.handle("op-1", twoPass(func(p *agentv1.BackupParams) { p.HotLimitS = 1 }))
		r := h.result("op-1")
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || r.GetDetail() != "hot_limit" || r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_HOT_PASS {
			t.Fatalf("result %v", r)
		}
		h.untouched()
	})
}

func (h *harness) waitService(match func(*fakeService) bool) {
	h.t.Helper()
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(2 * time.Millisecond) {
		if h.service(match) != nil {
			return
		}
	}
	h.t.Fatal("service container not started")
}

// Only the first pass worked: the central is told no snapshot of a backup.
func TestSecondPassFailureReportsNoCopy(t *testing.T) {
	e := newFakeStack()
	e.script = restic{cold: func(e *fakeEngine, s *fakeService) { e.exit(s, 1) }}.script
	h := newHarness(t, e)
	h.handle("op-1", twoPass())
	r := h.result("op-1")
	br := r.GetBackup()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || br.GetSnapshotId() != "" || br.GetSummary() != nil || br.GetHotSnapshotId() != hotID {
		t.Errorf("result %v", r)
	}
	h.allRunning()
}

func TestRecoveryDuringTheFirstPass(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := &harness{t: t, e: e, dir: t.TempDir()}
	j, err := OpenJournal(h.dir, nil)
	if err != nil {
		t.Fatal(err)
	}
	name := DefaultNamePrefix + "op-1-hot"
	writeEntry(t, j, "op-1", StatePreparing, false, name)
	e.services = append(e.services, &fakeService{id: "svc-hot", spec: ServiceSpec{Name: name}, code: 0})
	h.ex = newExecutor(e, h.dir)
	if err := h.ex.Recover(t.Context()); err != nil {
		t.Fatal(err)
	}
	h.start()
	h.untouched()
	h.ex.mu.Lock()
	br := h.ex.results["op-1"].GetBackup()
	h.ex.mu.Unlock()
	if br == nil || br.GetSnapshotId() != "" || slices.Contains(br.GetWarnings(), "copy_outcome_unknown") {
		t.Errorf("result %v", br)
	}
}
