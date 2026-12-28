//go:build integration

// Integration test against a real Docker Engine, restic 0.20.0 and an
// append-only "rclone serve restic" repository (the node side of stage 5).
// Run by "./dev go-integration-backup", which builds a static agent binary and
// this test binary, starts the repository (fw-bit-rclone on network fw-bit-net)
// and runs the test binary in a container with the Docker socket and the
// worktree mounted at the same absolute path.
//
// No image is built: the service container is restic/restic:0.20.0 with the
// agent binary mounted read-only as the helper (in production both are in the
// agent image). Every Docker object it creates is named fw-bit-* and removed.
package backup

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"
	"google.golang.org/protobuf/proto"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

const (
	itProject  = "fw-bit"
	itResticIm = "restic/restic:0.20.0"
	itBusybox  = "busybox:1.37"
	itVolume   = "fw-bit-data"
	itPassword = "wa6-test-only-password"
)

type itEnv struct {
	t      *testing.T
	dc     *client.Client
	ctx    context.Context
	net    string
	base   string
	agent  string
	work   string
	frames []*agentv1.Frame
	mu     sync.Mutex
	// onStep is called with every step transition, inside the executor's own call: the next
	// step starts only when it returns.
	onStep func(op, step, state string)
}

// runOnce runs a short container to the end and returns its exit code and output.
func (it *itEnv) runOnce(name, image string, cmd []string, env []string, mounts []mount.Mount) (int, string) {
	it.t.Helper()
	_, _ = it.dc.ContainerRemove(it.ctx, name, client.ContainerRemoveOptions{Force: true})
	hc := &container.HostConfig{Mounts: mounts}
	if it.net != "" {
		hc.NetworkMode = container.NetworkMode(it.net)
	}
	c, err := it.dc.ContainerCreate(it.ctx, client.ContainerCreateOptions{Name: name,
		Config: &container.Config{Image: image, Entrypoint: cmd[:1], Cmd: cmd[1:], Env: env}, HostConfig: hc})
	if err != nil {
		it.t.Fatalf("create %s: %v", name, err)
	}
	defer func() {
		_, _ = it.dc.ContainerRemove(context.Background(), c.ID, client.ContainerRemoveOptions{Force: true})
	}()
	w := it.dc.ContainerWait(it.ctx, c.ID, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := it.dc.ContainerStart(it.ctx, c.ID, client.ContainerStartOptions{}); err != nil {
		it.t.Fatalf("start %s: %v", name, err)
	}
	code := -1
	select {
	case r := <-w.Result:
		code = int(r.StatusCode)
	case err := <-w.Error:
		it.t.Fatalf("wait %s: %v", name, err)
	}
	logs, err := it.dc.ContainerLogs(it.ctx, c.ID, client.ContainerLogsOptions{ShowStdout: true, ShowStderr: true})
	var out bytes.Buffer
	if err == nil {
		_, _ = stdcopy.StdCopy(&out, &out, logs)
		_ = logs.Close()
	}
	return code, out.String()
}

func (it *itEnv) stackContainer(name, service, dependsOn string, health bool, mounts []mount.Mount) {
	it.t.Helper()
	_, _ = it.dc.ContainerRemove(it.ctx, name, client.ContainerRemoveOptions{Force: true})
	labels := map[string]string{inventory.LabelProject: itProject, inventory.LabelService: service}
	if dependsOn != "" {
		labels[inventory.LabelDependsOn] = dependsOn
	}
	cfg := &container.Config{Image: itBusybox, Cmd: []string{"sleep", "3600"}, Labels: labels, StopSignal: "SIGKILL"}
	if health {
		cfg.Healthcheck = &container.HealthConfig{Test: []string{"CMD", "true"}, Interval: time.Second, Timeout: time.Second, Retries: 3}
	}
	c, err := it.dc.ContainerCreate(it.ctx, client.ContainerCreateOptions{Name: name, Config: cfg,
		HostConfig: &container.HostConfig{Mounts: mounts, NetworkMode: "none"}})
	if err != nil {
		it.t.Fatalf("create %s: %v", name, err)
	}
	if _, err := it.dc.ContainerStart(it.ctx, c.ID, client.ContainerStartOptions{}); err != nil {
		it.t.Fatalf("start %s: %v", name, err)
	}
}

func (it *itEnv) running(name string) bool {
	r, err := it.dc.ContainerInspect(it.ctx, name, client.ContainerInspectOptions{})
	return err == nil && r.Container.State != nil && r.Container.State.Running
}

func (it *itEnv) send(f *agentv1.Frame) error {
	it.mu.Lock()
	it.frames = append(it.frames, f)
	hook := it.onStep
	it.mu.Unlock()
	if ev := f.GetBackupStepEvent(); ev != nil && hook != nil {
		hook(ev.GetOperationId(), ev.GetStep(), ev.GetState())
	}
	return nil
}

func (it *itEnv) result(id string) *agentv1.OperationResult {
	it.t.Helper()
	deadline := time.Now().Add(4 * time.Minute)
	for time.Now().Before(deadline) {
		it.mu.Lock()
		for _, f := range it.frames {
			if r := f.GetOperationResult(); r != nil && r.GetOperationId() == id {
				it.mu.Unlock()
				return r
			}
		}
		it.mu.Unlock()
		time.Sleep(100 * time.Millisecond)
	}
	it.t.Fatalf("no result for %s", id)
	return nil
}

func (it *itEnv) logText(id string) string {
	it.mu.Lock()
	defer it.mu.Unlock()
	var b strings.Builder
	for _, f := range it.frames {
		if l := f.GetLogLines(); l != nil && l.GetOperationId() == id {
			for _, x := range l.GetLines() {
				fmt.Fprintf(&b, "%d %s\n", x.GetSeq(), x.GetText())
			}
		}
	}
	return b.String()
}

// twoPasses proves with real restic that the backup holds what the files held when the
// stack stopped, also for a file written through a memory map: such a write does not move
// the file's date while its page is dirty, so the first pass cannot be the reference.
func (it *itEnv) twoPasses(ex *Executor, p *agentv1.BackupParams, file, parent string) {
	t := it.t
	t.Helper()
	mapped := bytes.Repeat([]byte("0"), 1<<20)
	if err := os.WriteFile(file, mapped, 0o600); err != nil {
		t.Fatal(err)
	}
	fd, err := os.OpenFile(file, os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer fd.Close()
	page, err := syscall.Mmap(int(fd.Fd()), 0, len(mapped), syscall.PROT_READ|syscall.PROT_WRITE, syscall.MAP_SHARED)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = syscall.Munmap(page) }()
	stamp := func() string {
		st, err := os.Stat(file)
		if err != nil {
			t.Error(err)
			return ""
		}
		sys := st.Sys().(*syscall.Stat_t)
		return fmt.Sprint(sys.Mtim, sys.Ctim, sys.Size, sys.Ino)
	}
	at := func(id, step string, do func()) {
		it.mu.Lock()
		defer it.mu.Unlock()
		prev := it.onStep
		it.onStep = func(o, s, state string) {
			if prev != nil {
				prev(o, s, state)
			}
			if o == id && s == step && state == StepDone {
				do()
			}
		}
	}
	env := []string{"RESTIC_PASSWORD=" + itPassword, "RESTIC_CACHE_DIR=/tmp/c"}
	head := func(snapshot string) string {
		code, out := it.runOnce("fw-bit-dump", itResticIm, []string{"sh", "-c",
			`/usr/bin/restic -q -r "$0" dump "$1" "$2" | head -c 4`, "rest:" + p.GetRepositoryUrl(), snapshot, "/data/binds" + file}, env, nil)
		if code != 0 {
			t.Fatalf("dump: %d %s", code, out)
		}
		return out
	}
	backup := func(id, parent string) *agentv1.BackupResult {
		q := proto.Clone(p).(*agentv1.BackupParams)
		q.HotLimitS, q.ParentSnapshotId = 600, parent
		ex.Handle(op(id, q), it.send)
		r := it.result(id)
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("result %v\nlog:\n%s", r, it.logText(id))
		}
		return r.GetBackup()
	}

	// A program that writes all the time, until the stack stops. After the copy one more
	// write: the change the next backup meets.
	const one, two = "0193a1b2-0000-7000-8000-00000000it05", "0193a1b2-0000-7000-8000-00000000it06"
	stop, stopped := make(chan struct{}), make(chan string, 1)
	go func() {
		for n := 1; ; n++ {
			v := fmt.Sprintf("%04d", n)
			copy(page, v)
			select {
			case <-stop:
				stopped <- v
				return
			case <-time.After(20 * time.Millisecond):
			}
		}
	}()
	var last string
	at(one, StepStop, func() {
		close(stop)
		last = <-stopped
	})
	var afterMoved bool
	at(one, StepCopy, func() {
		before := stamp()
		copy(page, "last")
		afterMoved = before != stamp()
	})
	b := backup(one, parent)
	t.Logf("last write before the copy %s; the write after it moved the attributes: %v", last, afterMoved)
	if hot := head(b.GetHotSnapshotId()); hot == last {
		t.Errorf("the first pass already holds the last write %q", hot)
	}
	if got := head(b.GetSnapshotId()); got != last || b.GetFullCheckReason() != "" {
		t.Fatalf("the backup holds %q, want %q; full check %q\nlog:\n%s", got, last, b.GetFullCheckReason(), it.logText(one))
	}

	// The next backup: "last" may have come without a trace. Either way it is copied, and
	// without a trace only because the first pass compared the content.
	b2 := backup(two, b.GetSnapshotId())
	want := fullHiddenChange
	if afterMoved {
		want = ""
	}
	if got := head(b2.GetSnapshotId()); got != "last" || b2.GetFullCheckReason() != want {
		t.Fatalf("the backup holds %q, full check %q, want %q\nlog:\n%s", got, b2.GetFullCheckReason(), want, it.logText(two))
	}

	// A first copy names no parent: restic must not pick the newest snapshot by itself.
	b3 := backup("0193a1b2-0000-7000-8000-00000000it07", "")
	if b3.GetFullCheckReason() != fullFirstCopy || b3.GetSummary().GetFilesUnmodified() != 0 {
		t.Fatalf("first copy %v", b3)
	}
	// Only backups carry the tag of the copies.
	code, out := it.runOnce("fw-bit-hot", itResticIm, []string{"restic", "-r", "rest:" + p.GetRepositoryUrl(), "snapshots", "--json",
		"--tag", "fw-kind=data"}, env, nil)
	if code != 0 || strings.Contains(out, b.GetHotSnapshotId()) || !strings.Contains(out, b.GetSnapshotId()) {
		t.Fatalf("snapshots: %d %s", code, out)
	}
	_ = os.Remove(file)
}

func TestIntegrationBackup(t *testing.T) {
	it := &itEnv{t: t, net: os.Getenv("FW_IT_NET"), base: os.Getenv("FW_IT_REPO_BASE"), agent: os.Getenv("FW_IT_AGENT_BIN"),
		work: os.Getenv("FW_IT_WORK")}
	if it.net == "" || it.base == "" || it.agent == "" || it.work == "" {
		t.Skip("FW_IT_NET, FW_IT_REPO_BASE, FW_IT_AGENT_BIN and FW_IT_WORK are set by ./dev go-integration-backup")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer dc.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Minute)
	defer cancel()
	it.dc, it.ctx = dc, ctx

	names := []string{"fw-bit-db", "fw-bit-app"}
	t.Cleanup(func() {
		for _, n := range names {
			_, _ = dc.ContainerRemove(context.Background(), n, client.ContainerRemoveOptions{Force: true})
		}
		_, _ = dc.VolumeRemove(context.Background(), itVolume, client.VolumeRemoveOptions{Force: true})
	})

	// Fixture data: a volume with a 0000 file owned by another uid (restic needs
	// DAC_READ_SEARCH, B3) and a bind directory whose path has a space and a comma.
	_, _ = dc.VolumeRemove(ctx, itVolume, client.VolumeRemoveOptions{Force: true})
	if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: itVolume}); err != nil {
		t.Fatal(err)
	}
	vm := []mount.Mount{{Type: mount.TypeVolume, Source: itVolume, Target: "/v"}}
	saveNet := it.net
	it.net = ""
	if code, out := it.runOnce("fw-bit-fill", itBusybox, []string{"sh", "-c",
		"mkdir -p /v/d && head -c 300000 /dev/urandom > /v/d/blob && echo locked > /v/locked && chmod 000 /v/locked && chown 1234:1234 /v/locked"},
		nil, vm); code != 0 {
		t.Fatalf("fill: %d %s", code, out)
	}
	it.net = saveNet
	bind := filepath.Join(it.work, "srv data,1")
	_ = os.RemoveAll(bind)
	if err := os.MkdirAll(bind, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bind, "conf.txt"), []byte("wa6 fixture\n"), 0o600); err != nil {
		t.Fatal(err)
	}

	// Repository: created through the append-only node route (new files only).
	repoURL := it.base + "/repo/" + testDestID + "/" + testRepoID + "/"
	if code, out := it.runOnce("fw-bit-init", itResticIm, []string{"restic", "-r", "rest:" + repoURL, "init"},
		[]string{"RESTIC_PASSWORD=" + itPassword, "RESTIC_CACHE_DIR=/tmp/c"}, nil); code != 0 {
		t.Fatalf("restic init: %d %s", code, out)
	}

	it.stackContainer("fw-bit-db", "db", "", true, vm)
	it.stackContainer("fw-bit-app", "app", "db:service_healthy:false", false,
		[]mount.Mount{{Type: mount.TypeBind, Source: bind, Target: "/conf"}})

	j, err := OpenJournal(filepath.Join(t.TempDir(), "journal"), nil)
	if err != nil {
		t.Fatal(err)
	}
	ex := &Executor{
		Engine:         &DockerEngine{API: dc},
		Scan:           (&inventory.Scanner{API: dc, Hostname: os.Hostname}).Scan,
		Journal:        j,
		NodeID:         func() string { return testNodeID },
		RepositoryBase: mustURL(it.base),
		Service: ServiceConfig{Image: itResticIm, Networks: []string{it.net}, NamePrefix: "fw-bit-svc-",
			HelperCmd: []string{"/fw/ferryway-agent", HelperCommand}, ResticPath: "/usr/bin/restic",
			ExtraMounts: []Mount{{Source: it.agent, Target: "/fw/ferryway-agent"}}},
		Timing: Timing{Stability: 2 * time.Second},
	}
	exCtx, stopEx := context.WithCancel(ctx)
	ex.Start(exCtx)
	defer func() {
		stopEx()
		ex.Wait()
	}()
	ex.Connected(it.send, nil)

	p := &agentv1.BackupParams{StackKey: "compose:" + itProject, StackId: testStackID, Volumes: []string{itVolume},
		Binds: []string{bind}, Containers: names, RepositoryUrl: repoURL, RepositoryPassword: itPassword, HealthTimeoutS: 60}
	start := time.Now()
	ex.Handle(op("0193a1b2-0000-7000-8000-00000000it01", p), it.send)
	r := it.result("0193a1b2-0000-7000-8000-00000000it01")
	b := r.GetBackup()
	t.Logf("first copy: %v in %s, downtime %d ms, summary %v", r.GetOutcome(), time.Since(start).Round(time.Millisecond),
		b.GetDowntimeMs(), b.GetSummary())
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || b.GetSnapshotId() == "" || !b.GetComplete() ||
		b.GetSummary().GetTotalFilesProcessed() != 3 || b.GetHealthyAtUnixMs() == 0 {
		t.Fatalf("result %v\nlog:\n%s", r, it.logText(r.GetOperationId()))
	}
	for _, n := range names {
		if !it.running(n) {
			t.Fatalf("%s not running after the copy", n)
		}
	}
	// No service container left behind.
	if refs, _ := ex.Engine.ListServices(ctx, "fw-bit-svc-"); len(refs) != 0 {
		t.Fatalf("service containers left: %v", refs)
	}
	if strings.Contains(it.logText(r.GetOperationId()), itPassword) {
		t.Fatal("password in the operation log")
	}

	// Second copy with the first as parent: every file is seen unmodified (B3).
	p.ParentSnapshotId = b.GetSnapshotId()
	ex.Handle(op("0193a1b2-0000-7000-8000-00000000it02", p), it.send)
	r2 := it.result("0193a1b2-0000-7000-8000-00000000it02")
	if r2.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r2.GetBackup().GetSummary().GetFilesUnmodified() != 3 {
		t.Fatalf("second copy %v\nlog:\n%s", r2, it.logText(r2.GetOperationId()))
	}

	// The snapshot carries the host, the tags and the /data paths.
	code, out := it.runOnce("fw-bit-check", itResticIm, []string{"restic", "-r", "rest:" + repoURL, "snapshots", "--json",
		"--tag", "fw-stack=" + testStackID + ",fw-kind=data"}, []string{"RESTIC_PASSWORD=" + itPassword, "RESTIC_CACHE_DIR=/tmp/c"}, nil)
	if code != 0 || !strings.Contains(out, `"hostname":"`+testNodeID+`"`) || !strings.Contains(out, "fw-op=0193a1b2-0000-7000-8000-00000000it02") ||
		!strings.Contains(out, `"paths":["/data"]`) {
		t.Fatalf("snapshots: %d %s", code, out)
	}
	code, out = it.runOnce("fw-bit-ls", itResticIm, []string{"restic", "-r", "rest:" + repoURL, "ls", b.GetSnapshotId()},
		[]string{"RESTIC_PASSWORD=" + itPassword, "RESTIC_CACHE_DIR=/tmp/c"}, nil)
	for _, want := range []string{"/data/volumes/" + itVolume + "/locked", "/data/binds" + bind + "/conf.txt"} {
		if code != 0 || !strings.Contains(out, want) {
			t.Fatalf("ls lacks %q: %d %s", want, code, out)
		}
	}

	it.twoPasses(ex, p, filepath.Join(bind, "map.bin"), r2.GetBackup().GetSnapshotId())

	// Phase 2 migration.copy HOT: a copy of the running stack, never stopped; precopy tags.
	ex.Held = func(string) bool { return false }
	ex.RelocateHold = func(key, hold string) bool {
		return key == "compose:"+itProject && hold == "0193a1b2-0000-7000-8000-00000000it0s"
	}
	mop := func(id string, mode agentv1.MigrationCopyMode, hold string) *agentv1.Operation {
		o := op(id, p)
		o.Type, o.TypedParams = TypeMigrationCopy, &agentv1.Operation_MigrationCopy{MigrationCopy: &agentv1.MigrationCopyParams{
			Backup: p, Mode: mode, HoldOperationId: hold, MigrationId: "0193a1b2-0000-7000-8000-0000000000m1"}}
		return o
	}
	startedAt := func(n string) string {
		ins, _ := dc.ContainerInspect(ctx, n, client.ContainerInspectOptions{})
		return ins.Container.State.StartedAt
	}
	before := startedAt("fw-bit-db")
	// It reads every file and compares them with the last copy.
	p.ParentSnapshotId = r2.GetBackup().GetSnapshotId()
	ex.Handle(mop("0193a1b2-0000-7000-8000-00000000it15", agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_HOT, ""), it.send)
	rh := it.result("0193a1b2-0000-7000-8000-00000000it15")
	if rh.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || rh.GetMigrationCopy().GetCopy().GetSnapshotId() == "" ||
		rh.GetMigrationCopy().GetCopy().GetSummary().GetFilesUnmodified() != 0 || rh.GetMigrationCopy().GetCopy().GetFullCheckReason() != "" ||
		startedAt("fw-bit-db") != before || !it.running("fw-bit-app") {
		t.Fatalf("hot copy %v\nlog:\n%s", rh, it.logText(rh.GetOperationId()))
	}
	code, out = it.runOnce("fw-bit-hot", itResticIm, []string{"restic", "-r", "rest:" + repoURL, "snapshots", "--json",
		"--tag", "fw-copy=precopy,fw-migration=0193a1b2-0000-7000-8000-0000000000m1"},
		[]string{"RESTIC_PASSWORD=" + itPassword, "RESTIC_CACHE_DIR=/tmp/c"}, nil)
	if code != 0 || !strings.Contains(out, rh.GetMigrationCopy().GetCopy().GetSnapshotId()) {
		t.Fatalf("hot snapshot tags: %d %s", code, out)
	}
	// FINAL: the stack stopped under its hold (stopped by hand here); it stays stopped.
	for _, n := range []string{"fw-bit-app", "fw-bit-db"} {
		if _, err := dc.ContainerStop(ctx, n, client.ContainerStopOptions{}); err != nil {
			t.Fatal(err)
		}
	}
	// No copy to start from: every file is read, where restic by itself would have started from
	// the hot snapshot just made.
	p.ParentSnapshotId = ""
	ex.Handle(mop("0193a1b2-0000-7000-8000-00000000it16", agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_FINAL,
		"0193a1b2-0000-7000-8000-00000000it0s"), it.send)
	rf := it.result("0193a1b2-0000-7000-8000-00000000it16")
	if rf.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || rf.GetMigrationCopy().GetCopy().GetSnapshotId() == "" ||
		rf.GetMigrationCopy().GetCopy().GetSummary().GetFilesUnmodified() != 0 ||
		rf.GetMigrationCopy().GetCopy().GetFullCheckReason() != fullFirstCopy || it.running("fw-bit-db") || it.running("fw-bit-app") {
		t.Fatalf("final copy %v\nlog:\n%s", rf, it.logText(rf.GetOperationId()))
	}
	for _, n := range []string{"fw-bit-db", "fw-bit-app"} {
		if _, err := dc.ContainerStart(ctx, n, client.ContainerStartOptions{}); err != nil {
			t.Fatal(err)
		}
	}

	// Wrong password: refused before the stop, stack untouched.
	p.RepositoryPassword = "wa6-wrong-password"
	ex.Handle(op("0193a1b2-0000-7000-8000-00000000it03", p), it.send)
	r3 := it.result("0193a1b2-0000-7000-8000-00000000it03")
	if r3.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_PASSWORD || r3.GetBackup().GetStackTouched() {
		t.Fatalf("wrong password %v", r3)
	}

	// Recovery: the stack was left stopped by an interrupted backup.
	stopEx()
	ex.Wait()
	for _, n := range []string{"fw-bit-app", "fw-bit-db"} {
		if _, err := dc.ContainerStop(ctx, n, client.ContainerStopOptions{}); err != nil {
			t.Fatal(err)
		}
	}
	ids := map[string]string{}
	for _, n := range names {
		ins, _ := dc.ContainerInspect(ctx, n, client.ContainerInspectOptions{})
		ids[n] = ins.Container.ID
	}
	// The orphan service container of the interrupted copy, still running. busybox
	// sleep as PID 1 ignores SIGINT, so recovery needs the SIGKILL fallback (B3, B5).
	orphan := "fw-bit-svc-0193a1b2-0000-7000-8000-00000000it04"
	_, _ = dc.ContainerRemove(ctx, orphan, client.ContainerRemoveOptions{Force: true})
	oc, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: orphan,
		Config:     &container.Config{Image: itBusybox, Cmd: []string{"sleep", "3600"}, Labels: map[string]string{LabelComponent: "service"}},
		HostConfig: &container.HostConfig{NetworkMode: "none"}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		_, _ = dc.ContainerRemove(context.Background(), oc.ID, client.ContainerRemoveOptions{Force: true})
	})
	if _, err := dc.ContainerStart(ctx, oc.ID, client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	en := &Entry{OperationID: "0193a1b2-0000-7000-8000-00000000it04", Kind: TypeBackup, StackKey: "compose:" + itProject,
		State: StateCopying, HealthTimeoutS: 60, StoppedAt: time.Now(), ServiceContainer: orphan,
		Containers: []JContainer{
			{ID: ids["fw-bit-db"], Name: "fw-bit-db", WasRunning: true, StoppedByAgent: true, Order: 0},
			{ID: ids["fw-bit-app"], Name: "fw-bit-app", WasRunning: true, StoppedByAgent: true, Order: 1,
				Waits: []Wait{{ID: ids["fw-bit-db"], Want: WantHealthy}}},
		}}
	if err := j.Create(en); err != nil {
		t.Fatal(err)
	}
	ex2 := &Executor{Engine: ex.Engine, Scan: ex.Scan, Journal: j, NodeID: ex.NodeID, RepositoryBase: ex.RepositoryBase,
		Service: ex.Service, Timing: Timing{Stability: 2 * time.Second, StopGrace: 2 * time.Second}}
	if err := ex2.Recover(ctx); err != nil {
		t.Fatal(err)
	}
	for _, n := range names {
		if !it.running(n) {
			t.Fatalf("%s not restarted by the recovery", n)
		}
	}
	if _, err := dc.ContainerInspect(ctx, orphan, client.ContainerInspectOptions{}); err == nil {
		t.Fatal("orphan service container not removed")
	}
	got, _ := j.Load(en.OperationID)
	res, _ := got.LoadResult()
	if !got.Finished() || res.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED ||
		res.GetBackup().GetHealthyAtUnixMs() == 0 || !res.GetBackup().GetStaleLockPossible() {
		t.Fatalf("recovered entry %+v %v", got, res)
	}
	if !slices.ContainsFunc(ex2.ResyncEntries(), func(e *agentv1.JournalEntry) bool { return e.GetOperationId() == en.OperationID }) {
		t.Fatal("recovered entry not in resync")
	}
}
