package backup

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"

	"ferryway/agent/internal/inventory"
	"google.golang.org/protobuf/proto"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// ---------------------------------------------------------------- UTF-8

func TestTruncateKeepsValidUTF8(t *testing.T) {
	// Byte 256 falls inside a 2-byte rune: "a" shifts every "é" by one byte.
	out := "a" + strings.Repeat("é", 200)
	st := statusOf(container.InspectResponse{State: &container.State{Health: &container.Health{
		Status: "unhealthy", Log: []*container.HealthcheckResult{{Output: out}}}}})
	if !utf8.ValidString(st.LastHealthOutput) || len(st.LastHealthOutput) > MaxHealthOutput || len(st.LastHealthOutput) < MaxHealthOutput-1 {
		t.Fatalf("health output %d bytes, valid %v", len(st.LastHealthOutput), utf8.ValidString(st.LastHealthOutput))
	}
	for _, in := range []string{"ok\xff\xfe tail", strings.Repeat("\xff", 300), "x\xc3", strings.Repeat("€", 100)} {
		for _, f := range []func(string, int) string{clip, truncate} {
			got := f(in, 100)
			if !utf8.ValidString(got) || len(got) > 100 {
				t.Fatalf("%q -> %q", in, got)
			}
		}
	}
	// Text after an invalid byte is kept (replaced, not dropped).
	if got := clip("ok\xff tail", 100); got != "ok� tail" {
		t.Fatalf("clip %q", got)
	}
}

func TestLogBookInvalidUTF8(t *testing.T) {
	j, _ := OpenJournal(t.TempDir(), nil)
	var link Link
	sent := 0
	link.Set(func(f *agentv1.Frame) error {
		if _, err := proto.Marshal(f); err != nil {
			t.Fatalf("frame not encodable: %v", err)
		}
		sent += len(f.GetLogLines().GetLines())
		return nil
	})
	lb := &LogBook{Journal: j, Link: &link, Clock: realClock{}}
	lb.Open("op-1")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "restic: plain stderr \xff\xfe line")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "next")
	lb.Flush()
	if sent != 2 {
		t.Fatalf("sent %d", sent)
	}
}

func TestInvalidUTF8HealthOutputIsReported(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.ctrs["id-db"].unhealthyAlways = true
	e.ctrs["id-db"].healthOutput = "short \xc3 output" // what a byte cut used to leave
	h := newHarness(t, e)                              // the harness encodes every frame
	h.handle("op-u", params(func(p *agentv1.BackupParams) { p.HealthTimeoutS = 1 }))
	r := h.result("op-u")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_RESTART_UNHEALTHY {
		t.Fatalf("result %v", r)
	}
	en, err := h.ex.Journal.Load("op-u")
	if err != nil || len(en.Result) == 0 {
		t.Fatalf("result not journaled: %v", err)
	}
}

// ---------------------------------------------------------------- plan refresh

// probeThen runs change while the preflight probe runs, then the ok script.
func probeThen(change func(e *fakeEngine)) func(e *fakeEngine, s *fakeService) {
	return func(e *fakeEngine, s *fakeService) {
		if isProbe(s) {
			e.mu.Lock()
			change(e)
			e.mu.Unlock()
		}
		okScript(e, s)
	}
}

func TestContainerStartedDuringPreflightIsStopped(t *testing.T) {
	e := newFakeStack()
	e.script = probeThen(func(e *fakeEngine) { e.ctrs["id-init"].running = true })
	h := newHarness(t, e)
	h.handle("op-r1", params())
	r := h.result("op-r1")
	if r.GetBackup().GetSnapshotId() != snapID {
		t.Fatalf("result %v", r)
	}
	calls := e.Calls()
	if !slices.Contains(calls, "stop:wa6-demo-init-1") || !slices.Contains(calls, "start:wa6-demo-init-1") {
		t.Fatalf("calls %v", calls)
	}
}

func TestContainerStoppedDuringPreflightIsLeftStopped(t *testing.T) {
	e := newFakeStack()
	e.script = probeThen(func(e *fakeEngine) { e.ctrs["id-side"].running = false })
	h := newHarness(t, e)
	h.handle("op-r2", params())
	r := h.result("op-r2")
	if r.GetBackup().GetSnapshotId() != snapID {
		t.Fatalf("result %v", r)
	}
	if got := filter(e.Calls(), "stop:wa6-demo-side-1", "start:wa6-demo-side-1"); len(got) != 0 {
		t.Fatalf("side touched: %v", got)
	}
	if e.running("wa6-demo-side-1") {
		t.Fatal("side started")
	}
}

func TestContainerRecreatedDuringPreflight(t *testing.T) {
	e := newFakeStack()
	e.script = probeThen(func(e *fakeEngine) {
		c := e.ctrs["id-app"]
		delete(e.ctrs, "id-app")
		c.id = "id-app-new"
		e.ctrs[c.id] = c
	})
	h := newHarness(t, e)
	h.handle("op-r3", params())
	r := h.result("op-r3")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_STACK_CHANGED || r.GetBackup().GetStackTouched() {
		t.Fatalf("result %v", r)
	}
	if got := filter(e.Calls(), "stop:"); len(got) != 0 {
		t.Fatalf("stopped %v", got)
	}
}

// ---------------------------------------------------------------- volumes and binds

func TestCheckVolumes(t *testing.T) {
	e := newFakeStack()
	plan := &Plan{Mounts: []Mount{{Volume: true, Source: testVolume}, {Source: testBind}}}
	for _, c := range []struct {
		name string
		vi   VolumeInfo
		ok   bool
	}{
		{"local", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_LOCAL}, true},
		{"nfs", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_NFS}, false},
		{"cifs", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_CIFS}, false},
		{"plugin", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_PLUGIN}, false},
		{"bind-backed", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED, Device: "/srv/wa6-demo/db"}, true},
		{"bind-backed etc", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED, Device: "/etc/hosts"}, false},
		{"bind-backed proc", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED, Device: "/proc/1"}, false},
		{"bind-backed var", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED, Device: "/var"}, false},
		{"bind-backed relative", VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED, Device: "srv"}, false},
	} {
		e.volumes = map[string]VolumeInfo{testVolume: c.vi}
		err := CheckVolumes(context.Background(), e, plan, "/var/lib/docker")
		var inv *InvalidError
		if c.ok != (err == nil) || (err != nil && !errors.As(err, &inv)) {
			t.Errorf("%s: %v", c.name, err)
		}
	}
}

func TestNetworkVolumeRejected(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.volumes = map[string]VolumeInfo{testVolume: {Kind: agentv1.VolumeKind_VOLUME_KIND_NFS}}
	h := newHarness(t, e)
	h.handle("op-nfs", params())
	rj := h.rejected("op-nfs")
	if rj == nil || rj.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID || h.ex.Journal.Has("op-nfs") {
		t.Fatalf("rejected %v", rj)
	}
}

func TestBindHoldingDockerDataRefused(t *testing.T) {
	for _, c := range []struct{ bind, root string }{
		{"/var", "/var/lib/docker"}, {"/var/lib", "/var/lib/docker"}, {"/var/lib", ""},
		{"/data", "/data/docker"},
	} {
		e := newFakeStack()
		e.ctrs["id-app"].mounts = append(e.ctrs["id-app"].mounts, container.MountPoint{Type: mount.TypeBind, Source: c.bind})
		scan, _ := e.Scan(context.Background())
		_, err := BuildPlan(scan, params(func(p *agentv1.BackupParams) { p.Binds = []string{c.bind} }), c.root)
		var inv *InvalidError
		if !errors.As(err, &inv) {
			t.Errorf("bind %s root %q: %v", c.bind, c.root, err)
		}
	}
	if holdsDockerData("/var/lib/dockerx", "/var/lib/docker") || holdsDockerData("/srv", "") {
		t.Fatal("sibling or unrelated path refused")
	}
}

// containerd's data directory is not a system folder (owner decision of 11 Dec): a
// bind on it, below it, or holding it (Docker's root elsewhere) is copied.
func TestBindOnContainerdDataAccepted(t *testing.T) {
	for _, c := range []struct{ bind, root string }{
		{"/var/lib/containerd", ""},
		{"/var/lib/containerd/io.containerd.content.v1.content", "/var/lib/docker"},
		{"/var/lib", "/srv/fw-docker"},
	} {
		e := newFakeStack()
		e.ctrs["id-app"].mounts = append(e.ctrs["id-app"].mounts, container.MountPoint{Type: mount.TypeBind, Source: c.bind})
		scan, _ := e.Scan(context.Background())
		plan, err := BuildPlan(scan, params(func(p *agentv1.BackupParams) { p.Binds = []string{c.bind} }), c.root)
		if err != nil {
			t.Fatalf("bind %s root %q: %v", c.bind, c.root, err)
		}
		if !slices.ContainsFunc(plan.Mounts, func(m Mount) bool { return m.Source == c.bind && !m.Volume }) {
			t.Errorf("bind %s not in the plan", c.bind)
		}
	}
}

// ---------------------------------------------------------------- cancel during admission

func TestCancelDuringAdmission(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	gate := make(chan struct{})
	h.ex.Scan = func(ctx context.Context) (*inventory.Scan, error) {
		<-gate
		return e.Scan(ctx)
	}
	go h.handle("op-a", params())
	deadline := time.Now().Add(5 * time.Second)
	for !h.ex.Cancel("op-a") {
		if time.Now().After(deadline) {
			t.Fatal("cancel not taken during admission")
		}
		time.Sleep(time.Millisecond)
	}
	if h.ex.Cancel("other") {
		t.Fatal("cancel routing")
	}
	close(gate)
	r := h.result("op-a")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || r.GetBackup().GetStackTouched() {
		t.Fatalf("result %v", r)
	}
	if got := filter(e.Calls(), "stop:", "run:"); len(got) != 0 {
		t.Fatalf("touched %v", got)
	}
}

// ---------------------------------------------------------------- repository URL

func TestRepositoryURLWithBasePath(t *testing.T) {
	tail := "/repo/" + testDestID + "/" + testRepoID + "/"
	for _, base := range []string{testBase + "/prefix", testBase + "/prefix/"} {
		b := mustURL(base)
		if err := checkRepositoryURL(testBase+"/prefix"+tail, b); err != nil {
			t.Fatalf("base %s: %v", base, err)
		}
		for _, bad := range []string{testBase + tail, testBase + "/prefixx" + tail, testBase + "/prefix/.." + tail, testBase + "/other/prefix" + tail} {
			if err := checkRepositoryURL(bad, b); err == nil {
				t.Errorf("base %s accepted %s", base, bad)
			}
		}
	}
	if err := checkRepositoryURL(testBase+tail, mustURL(testBase+"/")); err != nil {
		t.Fatalf("root base with slash: %v", err)
	}
}

// ---------------------------------------------------------------- stale lock, recovery, retention

func TestPreflightKilledMayLeaveALock(t *testing.T) {
	e := newFakeStack()
	e.script = func(e *fakeEngine, s *fakeService) { <-s.stopped } // never answers, SIGINT ignored
	h := newHarness(t, e)
	h.ex.Timing.Preflight = 50 * time.Millisecond
	h.handle("op-l", params())
	b := h.result("op-l").GetBackup()
	if b.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_UNREACHABLE || !b.GetStaleLockPossible() {
		t.Fatalf("result %v", b)
	}
}

func TestRecoveryReadsTheExitOfAFinishedCopy(t *testing.T) {
	e := newFakeStack()
	for _, id := range []string{"id-db", "id-app", "id-side"} {
		e.ctrs[id].running = false
	}
	e.script = func(e *fakeEngine, s *fakeService) { e.exit(s, ExitOK) } // ended while the agent was down
	svc, _ := e.RunService(context.Background(), ServiceSpec{Name: DefaultNamePrefix + "op-done", Cmd: []string{"x", DataRoot}})
	<-svc.(*fakeService).stopped
	ex := newExecutor(e, t.TempDir())
	writeEntry(t, ex.Journal, "op-done", StateCopying, true, DefaultNamePrefix+"op-done")
	if err := ex.Recover(context.Background()); err != nil {
		t.Fatal(err)
	}
	en, _ := ex.Journal.Load("op-done")
	r, _ := en.LoadResult()
	b := r.GetBackup()
	if b.GetResticExitCode() != ExitOK || b.GetStaleLockPossible() || !slices.Contains(b.GetWarnings(), "copy_outcome_unknown") ||
		b.GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED || !b.GetStackTouched() {
		t.Fatalf("result %v", b)
	}
}

func TestLogsForgottenOnLateLogAckAndJournalPruned(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	dir := t.TempDir()
	// Two reported entries older than the retention.
	old, _ := OpenJournal(dir, func() time.Time { return time.Now().Add(-8 * 24 * time.Hour) })
	for _, id := range []string{"op-old1", "op-old2"} {
		en := &Entry{OperationID: id, Kind: TypeBackup, State: StateFinished, Reported: true}
		if err := old.Create(en); err != nil {
			t.Fatal(err)
		}
	}
	h := &harness{t: t, e: e, dir: dir}
	h.ex = newExecutor(e, dir)
	h.start()
	h.handle("op-f", params())
	h.result("op-f")
	h.ex.AckResult("op-f")
	if h.ex.Journal.Has("op-old1") || h.ex.Journal.Has("op-old2") || !h.ex.Journal.Has("op-f") {
		t.Fatal("journal not pruned after the result acknowledgement")
	}
	h.ex.logs.mu.Lock()
	kept := h.ex.logs.ops["op-f"] != nil
	h.ex.logs.mu.Unlock()
	if !kept {
		t.Fatal("logs forgotten before their acknowledgement")
	}
	h.ex.AckLogs("op-f", h.ex.logs.Seq("op-f"))
	h.ex.logs.mu.Lock()
	kept = h.ex.logs.ops["op-f"] != nil
	h.ex.logs.mu.Unlock()
	if kept {
		t.Fatal("logs kept after the late LogAck")
	}
}

// ---------------------------------------------------------------- downtime and scans

func TestTouchedAndDowntime(t *testing.T) {
	ex := &Executor{}
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	en := &Entry{StoppedAt: t0, StartedAt: t0.Add(5 * time.Second), UpAt: t0.Add(6 * time.Second), HealthyAt: t0.Add(16 * time.Second),
		Containers: []JContainer{{ID: "a"}, {ID: "b"}}}
	br := ex.resultOf(en)
	if br.GetStackTouched() || br.GetDowntimeMs() != 6000 {
		t.Fatalf("result %v", br)
	}
	en.Containers[1].StoppedByAgent, en.Containers[1].StopFailed = true, true
	if !ex.resultOf(en).GetStackTouched() {
		t.Fatal("a stop request that errored leaves the stack untouched")
	}
	en.UpAt, en.HealthyAt = time.Time{}, time.Time{}
	if ex.resultOf(en).GetDowntimeMs() != 5000 {
		t.Fatal("downtime without a healthy stack")
	}
}

func TestNoDockerScanAfterTheStop(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	h.ex.Service.Image, h.ex.Service.Networks = "", nil
	h.ex.Scan = func(ctx context.Context) (*inventory.Scan, error) {
		e.call("scan")
		s, err := e.Scan(ctx)
		if err == nil {
			s.Own = &inventory.Container{Inspect: container.InspectResponse{Image: "sha256:wa6"}}
		}
		return s, err
	}
	h.handle("op-n", params())
	if r := h.result("op-n"); r.GetBackup().GetSnapshotId() != snapID {
		t.Fatalf("result %v", r)
	}
	calls := e.Calls()
	first := slices.IndexFunc(calls, func(c string) bool { return strings.HasPrefix(c, "stop:") })
	if first < 0 || slices.Contains(calls[first:], "scan") {
		t.Fatalf("calls %v", calls)
	}
	e.mu.Lock()
	services := slices.Clone(e.services)
	e.mu.Unlock()
	for _, s := range services {
		if s.spec.Image != "sha256:wa6" {
			t.Fatalf("image %q", s.spec.Image)
		}
	}
	en, _ := h.ex.Journal.Load("op-n")
	if en.UpAt.IsZero() || en.UpAt.After(en.HealthyAt) || en.UpAt.Before(en.StartedAt) {
		t.Fatalf("up %v started %v healthy %v", en.UpAt, en.StartedAt, en.HealthyAt)
	}
}

// ---------------------------------------------------------------- unreachable timer

func TestOneRetryThenSlowFinalPhaseIsNotAborted(t *testing.T) {
	e := newFakeStack()
	e.script = func(e *fakeEngine, s *fakeService) {
		if isProbe(s) {
			okScript(e, s)
			return
		}
		// Reading done, one transient retry, then a long upload with no counter
		// moving: restic keeps printing the same status line (measured, 0.20.0).
		s.out(`{"message_type":"status","percent_done":1,"total_files":4,"files_done":4,"total_bytes":2000,"bytes_done":2000}`)
		time.Sleep(50 * time.Millisecond)
		s.errLine(`Save(<data/0011223344>) returned error, retrying after 1.49s: connection refused`)
		for range 60 {
			s.out(`{"message_type":"status","percent_done":1,"total_files":4,"files_done":4,"total_bytes":2000,"bytes_done":2000}`)
			time.Sleep(25 * time.Millisecond)
		}
		okScript(e, s)
	}
	h := newHarness(t, e)
	h.handle("op-q", params(func(p *agentv1.BackupParams) { p.RepositoryUnreachableGraceS = 1 }))
	r := h.result("op-q")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetBackup().GetSnapshotId() != snapID {
		t.Fatalf("result %v", r)
	}
}

func TestRepeatedRetriesStillAbort(t *testing.T) {
	e := newFakeStack()
	e.script = blockingScript(false, "Save(<data/11b0c25271>) returned error, retrying after 1.2s: connection refused")
	h := newHarness(t, e)
	h.handle("op-rr", params(func(p *agentv1.BackupParams) { p.RepositoryUnreachableGraceS = 1 }))
	if f := h.result("op-rr").GetBackup().GetFailure(); f != agentv1.BackupFailure_BACKUP_FAILURE_REPOSITORY_UNREACHABLE {
		t.Fatalf("failure %v", f)
	}
}

// ---------------------------------------------------------------- admission

// An id resent while the agent still admits it (scan and volume check, up to 2 x the scan
// timeout) is the same operation: DUPLICATE, not BUSY (BUSY makes the central requeue it
// and end its grant while the admission goes on).
func TestResendDuringAdmissionIsDuplicate(t *testing.T) {
	e := newFakeStack()
	h := newHarness(t, e)
	h.ex.mu.Lock()
	h.ex.reserved, h.ex.pendingID = true, "op-adm"
	h.ex.mu.Unlock()
	h.handle("op-adm", params())
	if r := h.rejected("op-adm"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("same id during admission: %v", r)
	}
	h.handle("op-other", params())
	if r := h.rejected("op-other"); r.GetReason() != agentv1.RejectReason_REJECT_REASON_BUSY {
		t.Fatalf("other id during admission: %v", r)
	}
	h.ex.mu.Lock()
	h.ex.reserved, h.ex.pendingID = false, ""
	h.ex.mu.Unlock()
}
