package backup

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// ---------------------------------------------------------------- order (B1)

func TestComputeOrder(t *testing.T) {
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	at := func(s int) time.Time { return t0.Add(time.Duration(s) * time.Second) }
	ms := []Member{
		{ID: "w1", Name: "p-worker-1", Service: "worker", Running: true, StartedAt: at(1), DependsOn: []Dependency{{"app", "service_started"}}},
		{ID: "w2", Name: "p-worker-2", Service: "worker", Running: true, StartedAt: at(1), DependsOn: []Dependency{{"app", "service_started"}}},
		{ID: "a", Name: "p-app-1", Service: "app", Running: true, StartedAt: at(5),
			DependsOn: []Dependency{{"db", "service_healthy"}, {"init", "service_completed_successfully"}}},
		{ID: "d", Name: "p-db-1", Service: "db", Running: true, StartedAt: at(9)},
		{ID: "i", Name: "p-init-1", Service: "init", Running: false, StartedAt: at(0)},
		{ID: "s", Name: "p-side-1", Service: "side", Running: true, StartedAt: at(0), NetworkTarget: "p-app-1"},
		{ID: "solo", Name: "p-solo-1", Service: "solo", Running: true, StartedAt: at(3)},
	}
	o := ComputeOrder(ms)
	want := []string{"solo", "d", "a", "s", "w1", "w2"}
	if !slices.Equal(o.Start, want) {
		t.Fatalf("start %v", o.Start)
	}
	rev := slices.Clone(want)
	slices.Reverse(rev)
	if !slices.Equal(o.Stop, rev) || !slices.Equal(o.NotRunning, []string{"i"}) || len(o.Warnings) != 0 {
		t.Fatalf("order %+v", o)
	}
	if !slices.Equal(o.Waits["a"], []Wait{{ID: "d", Want: WantHealthy}}) || !slices.Equal(o.Waits["s"], []Wait{{ID: "a", Want: WantRunning}}) {
		t.Fatalf("waits %v", o.Waits)
	}
}

func TestComputeOrderCycleAndContainerID(t *testing.T) {
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	ms := []Member{
		{ID: "x", Name: "x", Service: "x", Running: true, StartedAt: t0.Add(2 * time.Second), DependsOn: []Dependency{{"y", ""}}},
		{ID: "y", Name: "y", Service: "y", Running: true, StartedAt: t0, DependsOn: []Dependency{{"x", ""}}},
		// single containers: namespace target by full id, ties on StartedAt broken by name
		{ID: "0123456789abcdef", Name: "b-net", Running: true, StartedAt: t0},
		{ID: "z", Name: "a-sidecar", Running: true, StartedAt: t0, NetworkTarget: "0123456789abcdef"},
	}
	o := ComputeOrder(ms)
	if len(o.Warnings) != 1 || !strings.HasPrefix(o.Warnings[0], "dependency_cycle:") {
		t.Fatalf("warnings %v", o.Warnings)
	}
	if !slices.Equal(o.Start, []string{"0123456789abcdef", "z", "y", "x"}) {
		t.Fatalf("start %v", o.Start)
	}
}

// ---------------------------------------------------------------- health (B2)

// stepClock advances time by the waited duration at each After: the loops run
// instantly and deterministically.
type stepClock struct {
	mu  sync.Mutex
	now time.Time
}

func (c *stepClock) Now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.now
}

func (c *stepClock) After(d time.Duration) <-chan time.Time {
	c.mu.Lock()
	c.now = c.now.Add(d)
	n := c.now
	c.mu.Unlock()
	ch := make(chan time.Time, 1)
	ch <- n
	return ch
}

func TestHealthRule(t *testing.T) {
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	run := func(f func(now time.Duration) ContainerStatus, timeout time.Duration) (map[string]ContainerStatus, bool, time.Duration) {
		c := &stepClock{now: t0}
		h := &HealthWaiter{Clock: c, Poll: time.Second, Window: 10 * time.Second,
			Inspect: func(_ context.Context, id string) (ContainerStatus, error) { return f(c.Now().Sub(t0)), nil }}
		last, ok := h.WaitUp(context.Background(), []string{"c"}, t0.Add(timeout))
		return last, ok, c.Now().Sub(t0)
	}
	running := func(health string, restarts int, started time.Time) ContainerStatus {
		return ContainerStatus{ID: "c", Status: "running", Running: true, Health: health, RestartCount: restarts, StartedAt: started}
	}
	// No healthcheck: up after the 10 s window.
	if _, ok, took := run(func(time.Duration) ContainerStatus { return running("", 0, t0) }, time.Minute); !ok || took != 10*time.Second {
		t.Fatalf("plain: %v %v", ok, took)
	}
	// unhealthy for 20 s, then healthy: up at 30 s (no failure on the first unhealthy).
	f := func(d time.Duration) ContainerStatus {
		if d < 20*time.Second {
			return running("unhealthy", 0, t0)
		}
		return running("healthy", 0, t0)
	}
	if _, ok, took := run(f, time.Minute); !ok || took != 30*time.Second {
		t.Fatalf("unhealthy then healthy: %v %v", ok, took)
	}
	// Crash loop: Running stays true while RestartCount moves every 3 s (B2): never up.
	loop := func(d time.Duration) ContainerStatus {
		n := int(d / (3 * time.Second))
		st := running("", n, t0.Add(time.Duration(n)*3*time.Second))
		st.Restarting = d%(3*time.Second) == 0
		return st
	}
	last, ok, took := run(loop, time.Minute)
	if ok || took != time.Minute || last["c"].RestartCount < 10 {
		t.Fatalf("crash loop: %v %v %v", ok, took, last)
	}
	// Exited container: timeout.
	if _, ok, _ := run(func(time.Duration) ContainerStatus { return ContainerStatus{Status: "exited"} }, 5*time.Second); ok {
		t.Fatal("exited container up")
	}
	// WaitCondition: healthy wanted, healthy at 4 s.
	c := &stepClock{now: t0}
	h := &HealthWaiter{Clock: c, Poll: time.Second, Window: 10 * time.Second,
		Inspect: func(context.Context, string) (ContainerStatus, error) {
			if c.Now().Sub(t0) < 4*time.Second {
				return running("starting", 0, t0), nil
			}
			return running("healthy", 0, t0), nil
		}}
	if _, ok := h.WaitCondition(context.Background(), "c", WantHealthy, t0.Add(time.Minute)); !ok || c.Now().Sub(t0) != 4*time.Second {
		t.Fatalf("condition %v %v", ok, c.Now().Sub(t0))
	}
	if _, ok := h.WaitCondition(context.Background(), "c", WantRunning, t0.Add(time.Minute)); !ok {
		t.Fatal("running condition")
	}
}

// ---------------------------------------------------------------- restic output (B3)

func TestParseLine(t *testing.T) {
	l := ParseLine([]byte(`{"message_type":"status","percent_done":0.25,"bytes_done":5}`))
	if l.Kind != LineStatus || l.Status.PercentDone != 0.25 || l.Status.BytesDone != 5 || l.Status.TotalFiles != 0 {
		t.Fatalf("status %+v", l)
	}
	l = ParseLine([]byte(`{"message_type":"summary","snapshot_id":"abc","data_added":7}`)) // other keys omitted when zero
	if l.Kind != LineSummary || l.Summary.SnapshotID != "abc" || l.Summary.DataAdded != 7 || l.Summary.FilesNew != 0 {
		t.Fatalf("summary %+v", l)
	}
	l = ParseLine([]byte(`{"message_type":"error","error":{"message":"open /data/volumes/v/f: permission denied"},"during":"archival","item":"/data/volumes/v/f"}`))
	if l.Kind != LineError || l.During != "archival" || l.Item != "/data/volumes/v/f" || !strings.Contains(l.Message, "permission") {
		t.Fatalf("error %+v", l)
	}
	l = ParseLine([]byte(`{"message_type":"exit_error","code":3,"message":"Warning: at least one source file could not be read"}`))
	if l.Kind != LineExitError || l.Code != 3 {
		t.Fatalf("exit %+v", l)
	}
	if l = ParseLine([]byte("Save(<data/11b0c25271>) returned error, retrying after 46.221182502s: dial tcp: refused")); l.Kind != LineRetrying {
		t.Fatalf("retrying %+v", l)
	}
	for _, s := range []string{"signal interrupt received, cleaning up", "{not json", `{"message_type":"verbose_status"}`, ""} {
		if l = ParseLine([]byte(s)); l.Kind != LineOther {
			t.Fatalf("%q: %+v", s, l)
		}
	}
}

func TestExitCodes(t *testing.T) {
	pf := map[int]agentv1.BackupFailure{
		0: agentv1.BackupFailure_BACKUP_FAILURE_NONE, 10: agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_REPO_MISSING,
		11: agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_LOCKED, 12: agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_PASSWORD,
		1: agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED, 130: agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED,
	}
	for code, want := range pf {
		if got := PreflightFailure(code); got != want {
			t.Errorf("preflight %d: %v", code, got)
		}
	}
	for code, want := range map[int][2]bool{0: {true, true}, 3: {true, false}, 1: {}, 2: {}, 11: {}, 130: {}, 137: {}, 42: {}} {
		ok, complete := CopyOutcome(code)
		if ok != want[0] || complete != want[1] {
			t.Errorf("copy %d: %v %v", code, ok, complete)
		}
	}
}

// ---------------------------------------------------------------- journal (B5)

func TestJournal(t *testing.T) {
	dir := t.TempDir()
	now := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	j, err := OpenJournal(dir, func() time.Time { return now })
	if err != nil {
		t.Fatal(err)
	}
	if j.Create(&Entry{OperationID: "../x"}) == nil || j.Has("../x") {
		t.Fatal("path id accepted")
	}
	e := &Entry{OperationID: "op-1", Kind: TypeBackup, State: StateStopping}
	if err := j.Create(e); err != nil {
		t.Fatal(err)
	}
	if err := j.Create(&Entry{OperationID: "op-1"}); err != ErrExists {
		t.Fatalf("duplicate create: %v", err)
	}
	e.State = StateFinished
	if err := j.Save(e); err != nil {
		t.Fatal(err)
	}
	got, err := j.Load("op-1")
	if err != nil || got.Seq != 2 || got.State != StateFinished || got.Format != JournalFormat {
		t.Fatalf("load %+v %v", got, err)
	}
	fi, _ := os.Stat(filepath.Join(dir, "op-1.json"))
	if fi.Mode().Perm() != 0o600 {
		t.Fatalf("mode %v", fi.Mode())
	}
	// Result round trip.
	r := &agentv1.OperationResult{OperationId: "op-1", Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED,
		TypedResult: &agentv1.OperationResult_Backup{Backup: &agentv1.BackupResult{SnapshotId: "s"}}}
	_ = got.SetResult(r)
	back, err := got.LoadResult()
	if err != nil || back.GetBackup().GetSnapshotId() != "s" {
		t.Fatalf("result %v %v", back, err)
	}
	// Logs: append, torn last line skipped.
	_ = j.AppendLogs("op-1", []LogRecord{{Seq: 1, Text: "a"}, {Seq: 2, Text: "b"}})
	f, _ := os.OpenFile(filepath.Join(dir, "op-1.log"), os.O_APPEND|os.O_WRONLY, 0)
	_, _ = f.WriteString(`{"seq":3,"te`)
	_ = f.Close()
	recs, err := j.ReadLogs("op-1")
	if err != nil || len(recs) != 2 || recs[1].Text != "b" {
		t.Fatalf("logs %v %v", recs, err)
	}
	// A broken file is reported, not fatal.
	_ = os.WriteFile(filepath.Join(dir, "bad.json"), []byte("{"), 0o600)
	ents, bad, err := j.List()
	if err != nil || len(ents) != 1 || !slices.Equal(bad, []string{"bad.json"}) {
		t.Fatalf("list %v %v %v", ents, bad, err)
	}
	// Prune: unreported entries are kept; reported ones after 7 days.
	now = now.Add(8 * 24 * time.Hour)
	_ = j.Prune()
	if !j.Has("op-1") {
		t.Fatal("unreported entry pruned")
	}
	e.Reported = true
	now = now.Add(-8 * 24 * time.Hour)
	_ = j.Save(e)
	now = now.Add(8 * 24 * time.Hour)
	_ = j.Prune()
	if j.Has("op-1") {
		t.Fatal("reported entry kept after 7 days")
	}
	if _, err := os.Stat(filepath.Join(dir, "op-1.log")); err == nil {
		t.Fatal("log kept")
	}
}

// ---------------------------------------------------------------- logs

func TestLogBook(t *testing.T) {
	dir := t.TempDir()
	j, _ := OpenJournal(dir, nil)
	var link Link
	var sent []*agentv1.LogLine
	lb := &LogBook{Journal: j, Link: &link, Clock: realClock{}}
	lb.Open("op-1", "s3cret-value")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "one")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "the password is s3cret-value")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, strings.Repeat("é", 2000)+"\nsecond line")
	lb.Flush() // offline: written to disk, not sent
	recs, _ := j.ReadLogs("op-1")
	if len(recs) != 3 || recs[1].Text != withheldLogText || len(recs[2].Text) > MaxLogText || strings.Contains(recs[2].Text, "\n") {
		t.Fatalf("records %+v", recs)
	}
	link.Set(func(f *agentv1.Frame) error { sent = append(sent, f.GetLogLines().GetLines()...); return nil })
	lb.Flush()
	if len(sent) != 3 || sent[0].GetSeq() != 1 {
		t.Fatalf("sent %v", sent)
	}
	lb.Ack("op-1", 2)
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_WARN, "four")
	sent = nil
	lb.Flush()
	if len(sent) != 1 || sent[0].GetSeq() != 4 {
		t.Fatalf("after ack %v", sent)
	}
	// Reconnection: everything after the central's ack is sent again.
	sent = nil
	lb.Connected(map[string]uint64{"op-1": 2})
	lb.Flush()
	if len(sent) != 2 || sent[0].GetSeq() != 3 || lb.Done("op-1") {
		t.Fatalf("resend %v", sent)
	}
	lb.Ack("op-1", 4)
	if !lb.Done("op-1") {
		t.Fatal("not done")
	}
	// After an agent restart the numbering continues from the file.
	lb2 := &LogBook{Journal: j, Link: &link, Clock: realClock{}}
	lb2.Open("op-1")
	lb2.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "five")
	if lb2.Seq("op-1") != 5 {
		t.Fatalf("seq %d", lb2.Seq("op-1"))
	}
	if b, _ := os.ReadFile(filepath.Join(dir, "op-1.log")); strings.Contains(string(b), "s3cret-value") {
		t.Fatal("secret on disk")
	}
}

func TestLogBookLimit(t *testing.T) {
	j, _ := OpenJournal(t.TempDir(), nil)
	lb := &LogBook{Journal: j, Link: &Link{}, Clock: realClock{}}
	lb.Open("op-1")
	for range MaxLogLines + 50 {
		lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "x")
	}
	if lb.Seq("op-1") != MaxLogLines {
		t.Fatalf("seq %d", lb.Seq("op-1"))
	}
}

// ---------------------------------------------------------------- parameters

func TestValidateShape(t *testing.T) {
	base := mustURL(testBase)
	s, err := ValidateShape(params(), base)
	if err != nil || s.DowntimeLimit != DefaultDowntimeLimit || s.HealthTimeout != 2*time.Second || s.UnreachableGrace != DefaultUnreachableGrace {
		t.Fatalf("%+v %v", s, err)
	}
	bad := map[string]func(p *agentv1.BackupParams){
		"stack key":     func(p *agentv1.BackupParams) { p.StackKey = "compose:../x" },
		"stack id":      func(p *agentv1.BackupParams) { p.StackId = "x" },
		"nothing":       func(p *agentv1.BackupParams) { p.Volumes, p.Binds = nil, nil },
		"volume":        func(p *agentv1.BackupParams) { p.Volumes = []string{"../v"} },
		"repeated":      func(p *agentv1.BackupParams) { p.Volumes = []string{"v", "v"} },
		"relative bind": func(p *agentv1.BackupParams) { p.Binds = []string{"srv/x"} },
		"unclean bind":  func(p *agentv1.BackupParams) { p.Binds = []string{"/srv/../etc"} },
		"root bind":     func(p *agentv1.BackupParams) { p.Binds = []string{"/"} },
		"containers":    func(p *agentv1.BackupParams) { p.Containers = nil },
		"other host": func(p *agentv1.BackupParams) {
			p.RepositoryUrl = "https://example.test:8443/repo/" + testDestID + "/" + testRepoID + "/"
		},
		"other port": func(p *agentv1.BackupParams) {
			p.RepositoryUrl = "https://central.example.test:9443/repo/" + testDestID + "/" + testRepoID + "/"
		},
		"http": func(p *agentv1.BackupParams) {
			p.RepositoryUrl = "http://central.example.test:8443/repo/" + testDestID + "/" + testRepoID + "/"
		},
		"path":  func(p *agentv1.BackupParams) { p.RepositoryUrl = testBase + "/repo/" + testDestID + "/../x/" },
		"query": func(p *agentv1.BackupParams) { p.RepositoryUrl = testRepoURL() + "?create=true" },
		"user": func(p *agentv1.BackupParams) {
			p.RepositoryUrl = "https://u:p@central.example.test:8443/repo/" + testDestID + "/" + testRepoID + "/"
		},
		"password":    func(p *agentv1.BackupParams) { p.RepositoryPassword = "" },
		"password nl": func(p *agentv1.BackupParams) { p.RepositoryPassword = "a\nb" },
		"parent":      func(p *agentv1.BackupParams) { p.ParentSnapshotId = "abc" },
		"limit":       func(p *agentv1.BackupParams) { p.DowntimeLimitS = 8 * 24 * 3600 },
	}
	for name, m := range bad {
		if _, err := ValidateShape(params(m), base); err == nil {
			t.Errorf("%s accepted", name)
		} else if _, ok := err.(*InvalidError); !ok {
			t.Errorf("%s: %T", name, err)
		}
	}
	if _, err := ValidateShape(params(func(p *agentv1.BackupParams) { p.ParentSnapshotId = "" }), base); err != nil {
		t.Fatal("first copy without parent refused")
	}
	// Default port on both sides.
	if _, err := ValidateShape(params(func(p *agentv1.BackupParams) {
		p.RepositoryUrl = "https://central.example.test:443/repo/" + testDestID + "/" + testRepoID
	}), mustURL("https://central.example.test")); err != nil {
		t.Fatalf("default port: %v", err)
	}
	if ResticRepository("https://h/repo/a/b") != "rest:https://h/repo/a/b/" {
		t.Fatal("restic repository")
	}
}

func TestBuildPlan(t *testing.T) {
	e := newFakeStack()
	scan, _ := e.Scan(context.Background())
	plan, err := BuildPlan(scan, params(), "/var/lib/docker")
	if err != nil {
		t.Fatal(err)
	}
	if len(plan.Mounts) != 2 || plan.Policies["id-db"] != "unless-stopped" || !slices.Equal(plan.Order.Stop, []string{"id-side", "id-app", "id-db"}) {
		t.Fatalf("plan %+v", plan)
	}
	if _, err := BuildPlan(scan, params(func(p *agentv1.BackupParams) { p.Containers = append(p.Containers, "wa6-demo-new-1") }), ""); err != ErrStackChanged {
		t.Fatalf("stack changed: %v", err)
	}
	// A bind on the system list is refused even when the stack mounts it.
	e.ctrs["id-app"].mounts = append(e.ctrs["id-app"].mounts, container.MountPoint{Type: mount.TypeBind, Source: "/var/lib/docker/volumes"})
	scan, _ = e.Scan(context.Background())
	if _, err := BuildPlan(scan, params(func(p *agentv1.BackupParams) { p.Binds = []string{"/var/lib/docker/volumes"} }), "/var/lib/docker"); err == nil {
		t.Fatal("system path accepted")
	}
}

// ---------------------------------------------------------------- helper and service container

func TestHelperMain(t *testing.T) {
	dir := t.TempDir()
	var gotPath string
	var gotArgv, gotEnv []string
	in, _ := json.Marshal(HelperInput{Password: testPassword, CAPEM: "CA", ClientPEM: "CLIENT"})
	var stderr strings.Builder
	code := HelperMain([]string{"/usr/bin/restic", "--repo", "rest:https://h/repo/a/b/", "snapshots", "--json"}, strings.NewReader(string(in)),
		&stderr, dir, func(p string, argv, env []string) error {
			gotPath, gotArgv, gotEnv = p, argv, env
			return os.ErrPermission
		})
	if code != 2 || gotPath != "/usr/bin/restic" {
		t.Fatalf("code %d path %q", code, gotPath)
	}
	wantArgv := []string{"/usr/bin/restic", "--cacert", filepath.Join(dir, "ca.pem"), "--tls-client-cert", filepath.Join(dir, "client.pem"),
		"--repo", "rest:https://h/repo/a/b/", "snapshots", "--json"}
	if !slices.Equal(gotArgv, wantArgv) {
		t.Fatalf("argv %v", gotArgv)
	}
	if strings.Contains(strings.Join(gotArgv, " "), testPassword) || !slices.Contains(gotEnv, "RESTIC_PASSWORD="+testPassword) ||
		!slices.Contains(gotEnv, "RESTIC_PROGRESS_FPS=0.5") {
		t.Fatalf("env %v", gotEnv)
	}
	if b, _ := os.ReadFile(filepath.Join(dir, "client.pem")); string(b) != "CLIENT" {
		t.Fatal("client file")
	}
	fi, _ := os.Stat(filepath.Join(dir, "client.pem"))
	if fi.Mode().Perm() != 0o600 {
		t.Fatalf("mode %v", fi.Mode())
	}
	if strings.Contains(stderr.String(), testPassword) {
		t.Fatal("password on stderr")
	}
	if HelperMain([]string{"/usr/bin/restic"}, strings.NewReader("{}"), &stderr, dir, nil) != 2 ||
		HelperMain([]string{"restic"}, strings.NewReader("{}"), &stderr, dir, nil) != 2 {
		t.Fatal("invalid input accepted")
	}
}

func TestServiceCreateOptions(t *testing.T) {
	o, err := ServiceCreateOptions(ServiceSpec{Name: "ferryway-backup-op", OperationID: "op", Image: "img", Cmd: []string{"/a", "b"},
		Networks: []string{"n1", "n2"},
		Mounts:   []Mount{{Volume: true, Source: "v", Target: VolumesRoot + "v"}, {Source: "/srv/x y,z:w", Target: BindsRoot + "/srv/x y,z:w"}}})
	if err != nil {
		t.Fatal(err)
	}
	hc := o.HostConfig
	seccomp := ""
	for _, opt := range hc.SecurityOpt {
		if strings.HasPrefix(opt, "seccomp=") {
			seccomp = opt
		}
	}
	if seccomp == "" || strings.Contains(seccomp, "open_by_handle_at") {
		t.Fatal("service container without the restricted seccomp profile")
	}
	if !hc.ReadonlyRootfs || !slices.Equal(hc.CapDrop, []string{"ALL"}) || !slices.Equal(hc.CapAdd, []string{"DAC_READ_SEARCH"}) ||
		!slices.Contains(hc.SecurityOpt, "no-new-privileges") || hc.Tmpfs["/run/fw"] == "" || hc.Tmpfs["/tmp"] == "" ||
		string(hc.NetworkMode) != "n1" || len(o.NetworkingConfig.EndpointsConfig) != 2 {
		t.Fatalf("host config %+v", hc)
	}
	for _, m := range hc.Mounts {
		if !m.ReadOnly {
			t.Fatalf("rw mount %+v", m)
		}
	}
	if hc.Mounts[0].Type != mount.TypeVolume || !hc.Mounts[0].VolumeOptions.NoCopy || hc.Mounts[1].Source != "/srv/x y,z:w" {
		t.Fatalf("mounts %+v", hc.Mounts)
	}
	if o.Config.Labels[LabelComponent] != "service" || o.Config.Labels[LabelOperation] != "op" || !o.Config.OpenStdin {
		t.Fatalf("config %+v", o.Config)
	}
	if len(o.Config.Env) != 0 {
		t.Fatal("environment set on the service container")
	}
}
