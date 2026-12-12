package backup

import (
	"context"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"

	"ferryway/agent/internal/longslot"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

type harness struct {
	t   *testing.T
	e   *fakeEngine
	ex  *Executor
	dir string

	mu     sync.Mutex
	frames []*agentv1.Frame
}

func mustURL(s string) *url.URL {
	u, err := url.Parse(s)
	if err != nil {
		panic(err)
	}
	return u
}

func newExecutor(e *fakeEngine, dir string) *Executor {
	j, err := OpenJournal(dir, nil)
	if err != nil {
		panic(err)
	}
	return &Executor{Engine: e, Scan: e.Scan, Journal: j, NodeID: func() string { return testNodeID },
		RepositoryBase: mustURL(testBase),
		TLS:            func() ([]byte, []byte, error) { return []byte("CA PEM"), []byte("CLIENT PEM"), nil },
		Service:        ServiceConfig{Image: "wa6-image", Networks: []string{"wa6-net"}},
		Timing: Timing{StopGrace: 150 * time.Millisecond, Stability: 20 * time.Millisecond, Poll: 5 * time.Millisecond,
			ProgressEvery: time.Millisecond, LogFlush: 10 * time.Millisecond}}
}

func newHarness(t *testing.T, e *fakeEngine) *harness {
	t.Helper()
	h := &harness{t: t, e: e, dir: t.TempDir()}
	h.ex = newExecutor(e, h.dir)
	h.start()
	return h
}

func (h *harness) start() {
	ctx, cancel := context.WithCancel(context.Background())
	h.ex.Start(ctx)
	h.t.Cleanup(func() {
		cancel()
		h.ex.Wait()
	})
	h.ex.Connected(h.send, nil)
}

func (h *harness) send(f *agentv1.Frame) error {
	// Encode like the real connection: proto3 refuses invalid UTF-8.
	if _, err := proto.Marshal(f); err != nil {
		h.t.Errorf("frame not encodable: %v", err)
		return err
	}
	h.mu.Lock()
	h.frames = append(h.frames, proto.Clone(f).(*agentv1.Frame))
	h.mu.Unlock()
	return nil
}

func (h *harness) all() []*agentv1.Frame {
	h.mu.Lock()
	defer h.mu.Unlock()
	return slices.Clone(h.frames)
}

func params(mut ...func(*agentv1.BackupParams)) *agentv1.BackupParams {
	p := &agentv1.BackupParams{StackKey: "compose:wa6-demo", StackId: testStackID, Volumes: []string{testVolume},
		Binds:         []string{testBind},
		Containers:    []string{"wa6-demo-app-1", "wa6-demo-db-1", "wa6-demo-init-1", "wa6-demo-side-1"},
		RepositoryUrl: testRepoURL(), RepositoryPassword: testPassword, ParentSnapshotId: parentID,
		HealthTimeoutS: 2}
	for _, m := range mut {
		m(p)
	}
	return p
}

func op(id string, p *agentv1.BackupParams) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeBackup, DeadlineUnixMs: time.Now().Add(5 * time.Minute).UnixMilli(),
		TypedParams: &agentv1.Operation_Backup{Backup: p}}
}

func (h *harness) handle(id string, p *agentv1.BackupParams) {
	h.ex.Handle(op(id, p), h.send)
}

func (h *harness) rejected(id string) *agentv1.OperationRejected {
	for _, f := range h.all() {
		if r := f.GetOperationRejected(); r != nil && r.GetOperationId() == id {
			return r
		}
	}
	return nil
}

func (h *harness) result(id string) *agentv1.OperationResult {
	h.t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		for _, f := range h.all() {
			if r := f.GetOperationResult(); r != nil && r.GetOperationId() == id {
				return r
			}
		}
		time.Sleep(5 * time.Millisecond)
	}
	h.t.Fatalf("no result for %s; calls %v", id, h.e.Calls())
	return nil
}

func (h *harness) waitCall(c string) {
	h.t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if slices.Contains(h.e.Calls(), c) {
			return
		}
		time.Sleep(2 * time.Millisecond)
	}
	h.t.Fatalf("call %q not seen: %v", c, h.e.Calls())
}

func filter(calls []string, prefixes ...string) []string {
	var out []string
	for _, c := range calls {
		for _, p := range prefixes {
			if strings.HasPrefix(c, p) {
				out = append(out, c)
			}
		}
	}
	return out
}

func (h *harness) allRunning() {
	h.t.Helper()
	for _, n := range []string{"wa6-demo-db-1", "wa6-demo-app-1", "wa6-demo-side-1"} {
		if !h.e.running(n) {
			h.t.Errorf("%s not running after the operation", n)
		}
	}
	if h.e.running("wa6-demo-init-1") {
		h.t.Error("the one-shot container was started")
	}
}

// noSecret checks that the password appears in no frame, journal file or log file.
func (h *harness) noSecret() {
	h.t.Helper()
	for _, f := range h.all() {
		b, _ := protojson.Marshal(f)
		if strings.Contains(string(b), testPassword) {
			h.t.Fatalf("password in a frame: %T", f.Body)
		}
	}
	ents, _ := os.ReadDir(h.dir)
	for _, de := range ents {
		b, _ := os.ReadFile(filepath.Join(h.dir, de.Name()))
		if strings.Contains(string(b), testPassword) {
			h.t.Fatalf("password in %s", de.Name())
		}
	}
}

func TestBackupSucceeds(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	h.handle("op-1", params())
	r := h.result("op-1")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("outcome %v %q", r.GetOutcome(), r.GetDetail())
	}
	b := r.GetBackup()
	if b.GetSnapshotId() != snapID || !b.GetComplete() || !b.GetStackTouched() || b.GetHealthyAtUnixMs() == 0 ||
		b.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_NONE || b.GetSummary().GetDataAdded() != 1500 || b.GetResticExitCode() != 0 {
		t.Fatalf("result %v", b)
	}
	if b.GetDowntimeMs() < 0 || b.GetStoppedAtUnixMs() == 0 || b.GetStartedAtUnixMs() < b.GetStoppedAtUnixMs() {
		t.Fatalf("times %v", b)
	}
	// B1: stop side, app, db; start db, app, side; the exited one-shot is left alone.
	got := filter(e.Calls(), "stop:", "start:")
	want := []string{"stop:wa6-demo-side-1", "stop:wa6-demo-app-1", "stop:wa6-demo-db-1",
		"start:wa6-demo-db-1", "start:wa6-demo-app-1", "start:wa6-demo-side-1"}
	if !slices.Equal(got, want) {
		t.Fatalf("order %v", got)
	}
	h.allRunning()
	// Probe before the stop, then the copy.
	calls := e.Calls()
	if calls[0] != "run:fw-stack="+testStackID+",fw-kind=data" || !slices.Contains(calls, "run:"+DataRoot) {
		t.Fatalf("calls %v", calls)
	}
	cp := e.services[1].spec
	cmd := strings.Join(cp.Cmd, " ")
	for _, s := range []string{DefaultAgentPath + " " + HelperCommand + " " + DefaultResticPath, "--repo rest:" + testRepoURL(),
		"--host " + testNodeID, "--parent " + parentID,
		"--tag fw-stack=" + testStackID + ",fw-op=op-1,fw-kind=data,fw-node=" + testNodeID} {
		if !strings.Contains(cmd, s) {
			t.Errorf("command lacks %q: %s", s, cmd)
		}
	}
	if strings.Contains(cmd, testPassword) || !strings.Contains(string(cp.Stdin), testPassword) {
		t.Fatal("password must travel on stdin only")
	}
	if cp.Name != DefaultNamePrefix+"op-1" || cp.Image != "wa6-image" || !slices.Equal(cp.Networks, []string{"wa6-net"}) {
		t.Fatalf("spec %+v", cp)
	}
	wantMounts := []Mount{{Volume: true, Source: testVolume, Target: VolumesRoot + testVolume}, {Source: testBind, Target: BindsRoot + testBind}}
	if !slices.Equal(cp.Mounts, wantMounts) || len(e.services[0].spec.Mounts) != 0 {
		t.Fatalf("mounts %v / probe %v", cp.Mounts, e.services[0].spec.Mounts)
	}
	// Steps and accepted frame.
	frames := h.all()
	if frames[0].GetOperationAccepted().GetOperationId() != "op-1" {
		t.Fatalf("first frame %v", frames[0])
	}
	var steps []string
	for _, s := range b.GetSteps() {
		steps = append(steps, s.GetStep()+":"+s.GetState())
	}
	wantSteps := []string{"prepare:running", "prepare:done", "stop:running", "stop:done", "copy:running", "copy:done",
		"start:running", "start:done", "health:running", "health:done"}
	if !slices.Equal(steps, wantSteps) {
		t.Fatalf("steps %v", steps)
	}
	var progress bool
	for _, f := range frames {
		if p := f.GetProgress(); p != nil && p.GetPercent() == 50 && p.GetBytesDone() == 1000 {
			progress = true
		}
	}
	if !progress {
		t.Error("no progress frame")
	}
	// Journal: finished, not reported until the ack; logs numbered from 1.
	en, err := h.ex.Journal.Load("op-1")
	if err != nil || !en.Finished() || en.Reported || en.Copy.SnapshotID != snapID {
		t.Fatalf("journal %+v %v", en, err)
	}
	h.ex.AckResult("op-1")
	if en, _ = h.ex.Journal.Load("op-1"); !en.Reported {
		t.Fatal("not reported after the ack")
	}
	time.Sleep(30 * time.Millisecond)
	var seqs []uint64
	for _, f := range h.all() {
		for _, l := range f.GetLogLines().GetLines() {
			seqs = append(seqs, l.GetSeq())
		}
	}
	for i, s := range seqs {
		if s != uint64(i+1) {
			t.Fatalf("log seq %v", seqs)
		}
	}
	if len(seqs) < 10 {
		t.Fatalf("too few log lines %v", seqs)
	}
	h.noSecret()

	// At most once: the same id is a duplicate, also for a new executor on the same journal.
	h.handle("op-1", params())
	if r := h.rejected("op-1"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("reject %v", r)
	}
	ex2 := newExecutor(e, h.dir)
	var rej *agentv1.OperationRejected
	ex2.Handle(op("op-1", params()), func(f *agentv1.Frame) error { rej = f.GetOperationRejected(); return nil })
	if rej.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("second executor %v", rej)
	}
}

func TestPreflightFailures(t *testing.T) {
	cases := []struct {
		name   string
		script func(e *fakeEngine, s *fakeService)
		want   agentv1.BackupFailure
	}{
		{"password", func(e *fakeEngine, s *fakeService) {
			s.errLine(`{"message_type":"exit_error","code":12,"message":"Fatal: wrong password or no key found"}`)
			e.exit(s, 12)
		}, agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_PASSWORD},
		{"missing", func(e *fakeEngine, s *fakeService) { e.exit(s, 10) }, agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_REPO_MISSING},
		{"locked", func(e *fakeEngine, s *fakeService) { e.exit(s, 11) }, agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_LOCKED},
		{"parent", func(e *fakeEngine, s *fakeService) { s.out(`[]`); e.exit(s, 0) }, agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_PARENT},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			e := newFakeStack()
			e.script = c.script
			h := newHarness(t, e)
			h.handle("op-p", params())
			r := h.result("op-p")
			if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || r.GetBackup().GetFailure() != c.want ||
				r.GetBackup().GetStackTouched() {
				t.Fatalf("result %v", r)
			}
			if got := filter(e.Calls(), "stop:", "start:"); len(got) != 0 {
				t.Fatalf("stack touched: %v", got)
			}
		})
	}
}

func TestPreflightUnreachable(t *testing.T) {
	e := newFakeStack()
	e.script = func(e *fakeEngine, s *fakeService) { // never answers, SIGINT ignored
		<-s.stopped
	}
	h := newHarness(t, e)
	h.ex.Timing.Preflight = 50 * time.Millisecond
	h.handle("op-u", params())
	r := h.result("op-u")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_UNREACHABLE {
		t.Fatalf("result %v", r)
	}
	if !slices.Contains(e.Calls(), "signal:SIGKILL") {
		t.Fatal("probe not killed")
	}
}

func TestCancelDuringCopy(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false)
	h := newHarness(t, e)
	h.handle("op-c", params())
	h.waitCall("run:" + DataRoot)
	if h.ex.CurrentOperation() != "op-c" {
		t.Fatal("not current")
	}
	if !h.ex.Cancel("op-c") || h.ex.Cancel("other") {
		t.Fatal("cancel routing")
	}
	r := h.result("op-c")
	b := r.GetBackup()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || b.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED ||
		b.GetSnapshotId() != "" || b.GetResticExitCode() != ExitInterrupted || b.GetStaleLockPossible() {
		t.Fatalf("result %v", r)
	}
	h.allRunning()
	if !slices.Contains(e.Calls(), "signal:SIGINT") || slices.Contains(e.Calls(), "signal:SIGKILL") {
		t.Fatalf("signals %v", e.Calls())
	}
	if h.ex.CurrentOperation() != "" {
		t.Fatal("still current")
	}
	h.noSecret()
}

func TestCancelKillsAfterGrace(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(true)
	h := newHarness(t, e)
	h.handle("op-k", params())
	h.waitCall("run:" + DataRoot)
	h.ex.Cancel("op-k")
	r := h.result("op-k")
	if !r.GetBackup().GetStaleLockPossible() || !slices.Contains(e.Calls(), "signal:SIGKILL") {
		t.Fatalf("result %v calls %v", r, e.Calls())
	}
	h.allRunning()
}

func TestCancelBeforeStop(t *testing.T) {
	e := newFakeStack()
	release := make(chan struct{})
	e.script = func(e *fakeEngine, s *fakeService) {
		<-release
		okScript(e, s)
	}
	h := newHarness(t, e)
	h.handle("op-b", params())
	h.waitCall("run:fw-stack=" + testStackID + ",fw-kind=data")
	h.ex.Cancel("op-b")
	close(release)
	r := h.result("op-b")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || r.GetBackup().GetStackTouched() {
		t.Fatalf("result %v", r)
	}
	if got := filter(e.Calls(), "stop:"); len(got) != 0 {
		t.Fatalf("stopped %v", got)
	}
}

func TestDowntimeLimit(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false)
	h := newHarness(t, e)
	h.handle("op-d", params(func(p *agentv1.BackupParams) { p.DowntimeLimitS = 1 }))
	r := h.result("op-d")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT ||
		r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_LIMIT {
		t.Fatalf("result %v", r)
	}
	h.allRunning()
}

func TestRepositoryUnreachable(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false, "Save(<data/11b0c25271>) returned error, retrying after 1.2s: connection refused")
	h := newHarness(t, e)
	h.handle("op-r", params(func(p *agentv1.BackupParams) { p.RepositoryUnreachableGraceS = 1 }))
	r := h.result("op-r")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
		r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_REPOSITORY_UNREACHABLE {
		t.Fatalf("result %v", r)
	}
	h.allRunning()
}

func TestCopyFailureAndIncomplete(t *testing.T) {
	e := newFakeStack()
	e.script = func(e *fakeEngine, s *fakeService) {
		if isProbe(s) {
			okScript(e, s)
			return
		}
		s.errLine(`{"message_type":"exit_error","code":1,"message":"Fatal: unable to save snapshot"}`)
		e.exit(s, 1)
	}
	h := newHarness(t, e)
	h.handle("op-f", params())
	r := h.result("op-f")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_COPY || !strings.Contains(r.GetDetail(), "exit 1") {
		t.Fatalf("result %v", r)
	}
	h.allRunning()

	e2 := newFakeStack()
	e2.script = func(e *fakeEngine, s *fakeService) {
		if isProbe(s) {
			okScript(e, s)
			return
		}
		s.errLine(`{"message_type":"error","error":{"message":"open /data/volumes/wa6-demo-data/locked: permission denied"},"during":"archival","item":"/data/volumes/wa6-demo-data/locked"}`,
			`{"message_type":"error","error":{"message":"x"},"during":"scan","item":"/data/binds/srv/wa6-demo/conf/k"}`,
			`{"message_type":"exit_error","code":3,"message":"Warning: at least one source file could not be read"}`)
		s.out(`{"message_type":"summary","snapshot_id":"` + snapID + `"}`)
		e.exit(s, 3)
	}
	h2 := newHarness(t, e2)
	h2.handle("op-i", params())
	r = h2.result("op-i")
	b := r.GetBackup()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || b.GetComplete() || b.GetUnreadableCount() != 2 ||
		!slices.Equal(b.GetUnreadable(), []string{"/data/volumes/wa6-demo-data/locked", "/data/binds/srv/wa6-demo/conf/k"}) ||
		!slices.Contains(b.GetWarnings(), "copy_incomplete") {
		t.Fatalf("result %v", r)
	}
}

func TestStopFailureRestartsWhatWasStopped(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.stopErr["wa6-demo-app-1"] = context.DeadlineExceeded
	h := newHarness(t, e)
	h.handle("op-s", params())
	r := h.result("op-s")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_STOP {
		t.Fatalf("result %v", r)
	}
	if slices.Contains(e.Calls(), "run:"+DataRoot) || slices.Contains(e.Calls(), "stop:wa6-demo-db-1") {
		t.Fatalf("calls %v", e.Calls())
	}
	h.allRunning()
}

func TestUnhealthyAfterRestart(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.ctrs["id-db"].unhealthyAlways = true
	h := newHarness(t, e)
	h.handle("op-h", params(func(p *agentv1.BackupParams) { p.HealthTimeoutS = 1 }))
	r := h.result("op-h")
	b := r.GetBackup()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || b.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_RESTART_UNHEALTHY ||
		b.GetSnapshotId() != snapID || b.GetHealthyAtUnixMs() != 0 || b.GetDowntimeMs() <= 0 {
		t.Fatalf("result %v", r)
	}
	var db *agentv1.BackupContainerState
	for _, c := range b.GetContainers() {
		if c.GetName() == "wa6-demo-db-1" {
			db = c
		}
	}
	if db == nil || db.GetUp() || db.GetHealth() != "unhealthy" || db.GetLastHealthOutput() != "check failed" || !db.GetStartedByAgent() {
		t.Fatalf("db %v", db)
	}
}

func TestRejections(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false)
	h := newHarness(t, e)

	h.handle("op-x", params(func(p *agentv1.BackupParams) {
		p.RepositoryUrl = "https://other.example.test:8443/repo/" + testDestID + "/" + testRepoID + "/"
	}))
	h.handle("op-y", params(func(p *agentv1.BackupParams) { p.Volumes = []string{"wa6-not-mounted"} }))
	h.handle("op-z", params(func(p *agentv1.BackupParams) { p.Binds = []string{"/var/run/docker.sock"} }))
	h.handle("op-w", params(func(p *agentv1.BackupParams) { p.StackKey = "compose:unknown" }))
	h.handle("op-v", params(func(p *agentv1.BackupParams) { p.RepositoryPassword = "" }))
	for _, id := range []string{"op-x", "op-y", "op-z", "op-w", "op-v"} {
		if r := h.rejected(id); r.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
			t.Fatalf("%s: %v", id, r)
		}
		if h.ex.Journal.Has(id) {
			t.Fatalf("%s journaled", id)
		}
	}
	expired := op("op-e", params())
	expired.DeadlineUnixMs = time.Now().Add(-time.Second).UnixMilli()
	h.ex.Handle(expired, h.send)
	if r := h.rejected("op-e"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_EXPIRED {
		t.Fatalf("expired %v", r)
	}

	h.handle("op-1", params())
	h.waitCall("run:" + DataRoot)
	h.handle("op-2", params())
	if r := h.rejected("op-2"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_BUSY || h.ex.Journal.Has("op-2") {
		t.Fatalf("busy %v", r)
	}
	h.handle("op-1", params())
	if r := h.rejected("op-1"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("duplicate %v", r)
	}
	h.ex.Cancel("op-1")
	h.result("op-1")

	// Stack changed: accepted, then failed without touching the stack.
	h.handle("op-3", params(func(p *agentv1.BackupParams) { p.Containers = p.Containers[:2] }))
	r := h.result("op-3")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_STACK_CHANGED || r.GetBackup().GetStackTouched() {
		t.Fatalf("stack changed %v", r)
	}
	// BUSY left no trace: the same id runs now.
	e.script = okScript
	h.handle("op-2", params())
	if r := h.result("op-2"); r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("op-2 %v", r)
	}
}

func TestShutdownInterruptsAndRestarts(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false)
	dir := t.TempDir()
	ex := newExecutor(e, dir)
	ctx, cancel := context.WithCancel(context.Background())
	ex.Start(ctx)
	var mu sync.Mutex
	var frames []*agentv1.Frame
	ex.Connected(func(f *agentv1.Frame) error { mu.Lock(); frames = append(frames, f); mu.Unlock(); return nil }, nil)
	ex.Handle(op("op-q", params()), func(*agentv1.Frame) error { return nil })
	deadline := time.Now().Add(5 * time.Second)
	for !slices.Contains(e.Calls(), "run:"+DataRoot) && time.Now().Before(deadline) {
		time.Sleep(2 * time.Millisecond)
	}
	cancel()
	ex.Wait()
	en, err := ex.Journal.Load("op-q")
	if err != nil || !en.Finished() || en.Failure != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED.String() {
		t.Fatalf("entry %+v %v", en, err)
	}
	for _, n := range []string{"wa6-demo-db-1", "wa6-demo-app-1", "wa6-demo-side-1"} {
		if !e.running(n) {
			t.Fatalf("%s not restarted at shutdown", n)
		}
	}
}

// writeEntry writes an unfinished journal entry as the executor would have left it.
func writeEntry(t *testing.T, j *Journal, id, st string, stopped bool, svcName string) {
	t.Helper()
	en := &Entry{OperationID: id, Kind: TypeBackup, StackKey: "compose:wa6-demo", State: st, HealthTimeoutS: 2,
		ServiceContainer: svcName,
		Containers: []JContainer{
			{ID: "id-db", Name: "wa6-demo-db-1", WasRunning: true, StoppedByAgent: stopped, Order: 0},
			{ID: "id-app", Name: "wa6-demo-app-1", WasRunning: true, StoppedByAgent: stopped, Order: 1, Waits: []Wait{{ID: "id-db", Want: WantHealthy}}},
			{ID: "id-side", Name: "wa6-demo-side-1", WasRunning: true, StoppedByAgent: stopped, Order: 2, Waits: []Wait{{ID: "id-app", Want: WantRunning}}},
			{ID: "id-init", Name: "wa6-demo-init-1", Order: -1},
		}}
	if stopped {
		en.StoppedAt = time.Now().Add(-time.Minute)
	}
	if err := j.Create(en); err != nil {
		t.Fatal(err)
	}
	if err := j.AppendLogs(id, []LogRecord{{Seq: 1, Text: "step prepare: running"}, {Seq: 2, Text: "step stop: running"}}); err != nil {
		t.Fatal(err)
	}
}

func TestRecoveryAfterAgentRestart(t *testing.T) {
	e := newFakeStack()
	for _, id := range []string{"id-db", "id-app", "id-side"} {
		e.ctrs[id].running = false
	}
	e.script = blockingScript(false)
	// An orphan service container of the interrupted copy, still running, and a leftover one.
	orphan, _ := e.RunService(context.Background(), ServiceSpec{Name: DefaultNamePrefix + "op-old", Cmd: []string{"x", DataRoot}})
	_, _ = e.RunService(context.Background(), ServiceSpec{Name: DefaultNamePrefix + "op-older-probe", Cmd: []string{"x", "y"}})
	_, _ = e.RunService(context.Background(), ServiceSpec{Name: "wa6-other-job", Cmd: []string{"x", "z"}})
	dir := t.TempDir()
	ex := newExecutor(e, dir)
	writeEntry(t, ex.Journal, "op-old", StateCopying, true, DefaultNamePrefix+"op-old")
	writeEntry(t, ex.Journal, "op-prep", StatePreparing, false, "")
	// A stale temp file from a torn write (B5).
	if err := os.WriteFile(filepath.Join(dir, ".op-old.json.tmp-123"), []byte("{"), 0o600); err != nil {
		t.Fatal(err)
	}
	ex = newExecutor(e, dir) // OpenJournal again: removes the temp file
	if _, err := os.Stat(filepath.Join(dir, ".op-old.json.tmp-123")); err == nil {
		t.Fatal("temp file kept")
	}
	if err := ex.Recover(context.Background()); err != nil {
		t.Fatal(err)
	}
	select {
	case <-orphan.(*fakeService).stopped:
	default:
		t.Fatal("orphan service container still running")
	}
	for _, n := range []string{"wa6-demo-db-1", "wa6-demo-app-1", "wa6-demo-side-1"} {
		if !e.running(n) {
			t.Fatalf("%s not restarted by the recovery", n)
		}
	}
	got := filter(e.Calls(), "start:")
	if !slices.Equal(got, []string{"start:wa6-demo-db-1", "start:wa6-demo-app-1", "start:wa6-demo-side-1"}) {
		t.Fatalf("start order %v", got)
	}
	refs, _ := e.ListServices(context.Background(), "")
	if len(refs) != 1 || refs[0].Name != "wa6-other-job" {
		t.Fatalf("services left %v", refs)
	}
	en, _ := ex.Journal.Load("op-old")
	if !en.Finished() || en.Failure != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED.String() {
		t.Fatalf("entry %+v", en)
	}
	// Resync and resend after the connection.
	entries := ex.ResyncEntries()
	if len(entries) != 2 {
		t.Fatalf("resync %v", entries)
	}
	for _, je := range entries {
		if je.GetState() != "finished" || je.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED {
			t.Fatalf("entry %v", je)
		}
		if je.GetOperationId() == "op-prep" && je.GetBackup().GetStackTouched() {
			t.Fatal("preparing entry marked touched")
		}
	}
	var frames []*agentv1.Frame
	ex.Connected(func(f *agentv1.Frame) error { frames = append(frames, proto.Clone(f).(*agentv1.Frame)); return nil },
		map[string]uint64{"op-old": 1})
	var results, logs []string
	var oldSeqs []uint64
	for _, f := range frames {
		if r := f.GetOperationResult(); r != nil {
			results = append(results, r.GetOperationId())
		}
		if l := f.GetLogLines(); l != nil {
			logs = append(logs, l.GetOperationId())
			if l.GetOperationId() == "op-old" {
				for _, x := range l.GetLines() {
					oldSeqs = append(oldSeqs, x.GetSeq())
				}
			}
		}
	}
	slices.Sort(results)
	if !slices.Equal(results, []string{"op-old", "op-prep"}) {
		t.Fatalf("results %v", results)
	}
	// Line 1 was acknowledged; numbering continues from the file (3, 4, ...).
	if len(oldSeqs) < 3 || oldSeqs[0] != 2 || oldSeqs[1] != 3 {
		t.Fatalf("op-old seqs %v", oldSeqs)
	}
	// The id stays refused.
	var rej *agentv1.OperationRejected
	ex.Handle(op("op-old", params()), func(f *agentv1.Frame) error { rej = f.GetOperationRejected(); return nil })
	if rej.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("reject %v", rej)
	}
}

func TestRestartRetriesTransientErrors(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.startErrN["wa6-demo-db-1"] = 1
	h := newHarness(t, e)
	h.handle("op-t", params(func(p *agentv1.BackupParams) { p.HealthTimeoutS = 3 }))
	h.waitCall("run:" + DataRoot)
	e.mu.Lock()
	e.inspectErrN["wa6-demo-app-1"] = 2
	e.mu.Unlock()
	r := h.result("op-t")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("result %v calls %v", r, e.Calls())
	}
	h.allRunning()
	if n := len(filter(e.Calls(), "start:wa6-demo-db-1")); n != 2 {
		t.Fatalf("db starts %d", n)
	}
}

func TestStopCompletingLateIsRestarted(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.stopErr["wa6-demo-app-1"] = context.DeadlineExceeded
	e.stopLater["wa6-demo-app-1"] = true
	h := newHarness(t, e)
	h.handle("op-l", params(func(p *agentv1.BackupParams) { p.HealthTimeoutS = 3 }))
	r := h.result("op-l")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_STOP {
		t.Fatalf("result %v", r)
	}
	h.allRunning()
	if !slices.Contains(e.Calls(), "start:wa6-demo-app-1") {
		t.Fatalf("app not started after its late stop: %v", e.Calls())
	}
}

func TestJournalWriteFailures(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("directory permissions do not stop root")
	}
	// The entry cannot be created: accepted, failed, stack untouched.
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	_ = os.Chmod(h.dir, 0o500)
	t.Cleanup(func() { _ = os.Chmod(h.dir, 0o700) })
	h.handle("op-j1", params())
	r := h.result("op-j1")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL || r.GetBackup().GetStackTouched() {
		t.Fatalf("create failure %v", r)
	}
	// The journal fails after the preflight: nothing is stopped.
	_ = os.Chmod(h.dir, 0o700)
	release := make(chan struct{})
	e.script = func(e *fakeEngine, s *fakeService) {
		<-release
		okScript(e, s)
	}
	h.handle("op-j2", params())
	h.waitCall("run:fw-stack=" + testStackID + ",fw-kind=data")
	_ = os.Chmod(h.dir, 0o500)
	close(release)
	r = h.result("op-j2")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL || r.GetBackup().GetStackTouched() {
		t.Fatalf("stop-time failure %v", r)
	}
	if got := filter(e.Calls(), "stop:"); len(got) != 0 {
		t.Fatalf("stopped without a journal entry: %v", got)
	}
	// In memory only: still answered as a duplicate and listed in the resync.
	h.handle("op-j1", params())
	if rej := h.rejected("op-j1"); rej.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("reject %v", rej)
	}
	if !slices.ContainsFunc(h.ex.ResyncEntries(), func(je *agentv1.JournalEntry) bool { return je.GetOperationId() == "op-j1" }) {
		t.Fatal("in-memory result not in resync")
	}
}

func TestSharedSlotWithRestore(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	h.ex.Slot = &longslot.Slot{}
	if !h.ex.Slot.Acquire("restore-1") { // a restore.* operation holds the node's slot
		t.Fatal("slot")
	}
	h.handle("op-s", params())
	if r := h.rejected("op-s"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_BUSY || h.ex.Journal.Has("op-s") {
		t.Fatalf("busy %v", r)
	}
	h.ex.Slot.Release("restore-1")
	h.handle("op-s", params())
	if r := h.result("op-s"); r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("op-s %v", r)
	}
	if got := h.ex.Slot.Holder(); got != "" {
		t.Fatalf("slot still held by %q", got)
	}
}

// A stack held stopped by a stack.stop (stage 10) is never backed up: the backup would start it.
func TestHeldStackRefused(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false)
	h := newHarness(t, e)
	h.ex.Held = func(key string) bool { return true }
	h.handle("op-held", params())
	r := h.rejected("op-held")
	if r.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID || !strings.Contains(r.GetDetail(), "stack_held") {
		t.Fatalf("got %v", r)
	}
	if h.ex.Journal.Has("op-held") {
		t.Fatal("journaled")
	}
}
