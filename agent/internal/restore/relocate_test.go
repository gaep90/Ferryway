package restore

import (
	"context"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/dockerfake"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// A restart of a node or of its agent never starts a stack a relocate stop took down, or was
// taking down: on the arrival node of a rolled back migration the old node may run it already.

const relocate = agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE

// cutEngine calls cut before each call that changes a container, numbered from 0.
type cutEngine struct {
	*fakeEngine
	n   int
	cut func(n int, call string)
}

func (c *cutEngine) step(call string) { c.cut(c.n, call); c.n++ }

func (c *cutEngine) ContainerUpdate(ctx context.Context, id string, o client.ContainerUpdateOptions) (client.ContainerUpdateResult, error) {
	c.step("update")
	return c.fakeEngine.ContainerUpdate(ctx, id, o)
}
func (c *cutEngine) ContainerStop(ctx context.Context, id string, o client.ContainerStopOptions) (client.ContainerStopResult, error) {
	c.step("stop")
	return c.fakeEngine.ContainerStop(ctx, id, o)
}
func (c *cutEngine) ContainerStart(ctx context.Context, id string, o client.ContainerStartOptions) (client.ContainerStartResult, error) {
	c.step("start")
	return c.fakeEngine.ContainerStart(ctx, id, o)
}

// moment is what is on the disk and in the Engine when the agent dies.
type moment struct {
	journal string
	call    string
	status  map[string]string
	policy  map[string]container.RestartPolicy
}

var relocateNames = []string{"wb10-app-web-1", "wb10-app-db-1", "wb10-app-job-1"}

// momentsOf runs a relocate stop and records the state before each Engine call.
func momentsOf(t *testing.T, prepare func(*fakeEngine)) []moment {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	if prepare != nil {
		prepare(h.f)
	}
	var out []moment
	h.e.API = &cutEngine{fakeEngine: h.f, cut: func(_ int, call string) {
		m := moment{journal: t.TempDir(), call: call, status: map[string]string{}, policy: map[string]container.RestartPolicy{}}
		if err := os.CopyFS(m.journal, os.DirFS(j.Dir())); err != nil {
			t.Fatal(err)
		}
		for _, n := range relocateNames {
			c, err := h.f.ContainerInspect(context.Background(), n, client.ContainerInspectOptions{})
			if err != nil {
				t.Fatal(err)
			}
			m.status[n], m.policy[c.Container.ID] = string(c.Container.State.Status), c.Container.HostConfig.RestartPolicy
		}
		out = append(out, m)
	}}
	op := stopOp("cut-1", relocate)
	if res, rej := h.do(op); rej != nil || res == nil {
		t.Fatalf("stop %v %v", res, rej)
	}
	return out
}

// restart brings the state of m up under a new executor. reboot: the whole node went down, and
// Docker started again the containers whose policy asks for it.
func restart(t *testing.T, m moment, reboot bool) (*harness, *backup.Journal) {
	return restartWith(t, m, reboot, nil)
}

func restartWith(t *testing.T, m moment, reboot bool, prepare func(*fakeEngine)) (*harness, *backup.Journal) {
	h := newHarness(t)
	holdStack(h)
	if prepare != nil {
		prepare(h.f)
	}
	for n, s := range m.status {
		h.f.status[n] = s
	}
	for id, p := range m.policy {
		h.f.updates[id] = p
	}
	if reboot {
		for _, n := range relocateNames {
			if p := m.policy[dockerfake.ID(n)]; p.Name == "always" || p.Name == "unless-stopped" && m.status[n] == "running" {
				h.f.status[n] = "running"
			} else {
				h.f.status[n] = "exited"
			}
		}
	}
	dir := t.TempDir() // each restart starts from the same files
	if err := os.CopyFS(dir, os.DirFS(m.journal)); err != nil {
		t.Fatal(err)
	}
	j, err := backup.OpenJournal(dir, nil)
	if err != nil {
		t.Fatal(err)
	}
	h.e.Journal = j
	if _, err := h.e.RecoverAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	return h, j
}

func wantHeldDown(t *testing.T, h *harness, id string) {
	t.Helper()
	if len(h.f.started) != 0 {
		t.Fatalf("started by the restart: %v", h.f.started)
	}
	for _, n := range relocateNames {
		c, err := h.f.ContainerInspect(context.Background(), n, client.ContainerInspectOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if c.Container.State.Running || c.Container.HostConfig.RestartPolicy.Name != container.RestartPolicyDisabled {
			t.Fatalf("%s: running %t, policy %q", n, c.Container.State.Running, c.Container.HostConfig.RestartPolicy.Name)
		}
	}
	if _, ok := h.e.RelocateHold("compose:wb10-app", id); !ok {
		t.Fatal("not held")
	}
}

func TestRelocateStopCutByARestartIsFinished(t *testing.T) {
	for name, prepare := range map[string]func(*fakeEngine){
		"stopping": nil,
		// A node going down refuses the stop before the agent is told to end: the undo that
		// follows is cut too.
		"undoing": func(f *fakeEngine) { f.stopErr["wb10-app-db-1"] = errors.New("engine: shutting down") },
	} {
		ms := momentsOf(t, prepare)
		if len(ms) < 5 { // three policies, two stops, then the undo's calls
			t.Fatalf("%s: %d calls", name, len(ms))
		}
		for i, m := range ms {
			for _, reboot := range []bool{false, true} {
				h, j := restart(t, m, reboot)
				t.Logf("%s: cut before call %d (%s), reboot %t", name, i, m.call, reboot)
				wantHeldDown(t, h, "cut-1")
				en, err := j.Load("cut-1")
				if err != nil {
					t.Fatal(err)
				}
				res, err := en.LoadResult()
				if err != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !res.GetStackStop().GetHeld() ||
					!slices.Equal(res.GetStackStop().GetAlreadyStopped(), []string{"wb10-app-job-1"}) || len(res.GetStackStop().GetStopped()) != 2 {
					t.Fatalf("result %v %v", res, err)
				}
				for _, p := range res.GetStackStop().GetPreviousPolicies() {
					if p.GetContainer() == "wb10-app-db-1" && p.GetName() != "always" {
						t.Fatalf("previous policy %v", p)
					}
				}
				// Only stack.start releases it: what ran before runs again, with its policy.
				start, _ := h.do(startOp("start-cut", "cut-1", agentv1.StackStartMode_STACK_START_MODE_HELD))
				if !start.GetStackStart().GetHoldReleased() || !slices.Equal(h.f.started, []string{"wb10-app-db-1", "wb10-app-web-1"}) ||
					h.f.updates[dockerfake.ID("wb10-app-db-1")].Name != "always" {
					t.Fatalf("start %v, started %v", start, h.f.started)
				}
			}
		}
	}
}

// The Engine refuses the end of a cut stop at the agent start: nothing is started, no result is
// invented, and the stop is finished as soon as the Engine allows it.
func TestCutRelocateStopIsRetriedNotUndone(t *testing.T) {
	ms := momentsOf(t, nil)
	refused := errors.New("engine: not now")
	for i, m := range ms {
		for _, start := range []bool{false, true} { // a stack.start arrives before the retry
			h, j := restartWith(t, m, true, func(f *fakeEngine) { f.stopErr["wb10-app-db-1"] = refused })
			if len(h.f.started) != 0 {
				t.Fatalf("cut %d: started %v", i, h.f.started)
			}
			h.e.TickHolds(context.Background())
			en, err := j.Load("cut-1")
			if err != nil || en.Result != nil || len(h.f.started) != 0 || !h.e.Held("compose:wb10-app") {
				t.Fatalf("cut %d: %v, result %t, started %v", i, err, en.Result != nil, h.f.started)
			}
			es := h.e.ResyncEntries(nil)
			if len(es) != 1 || es[0].GetState() != "running" || es[0].GetStackHold().GetState() != "stopping" {
				t.Fatalf("cut %d: resync %v", i, es)
			}
			delete(h.f.stopErr, "wb10-app-db-1")
			if start {
				res, _ := h.do(startOp("start-cut", "cut-1", agentv1.StackStartMode_STACK_START_MODE_HELD))
				if !res.GetStackStart().GetHoldReleased() {
					t.Fatalf("cut %d: start %v", i, res)
				}
				n := len(h.f.stopped)
				h.e.TickHolds(context.Background())
				if es := h.e.ResyncEntries(nil); len(h.f.stopped) != n || h.e.Held("compose:wb10-app") ||
					!slices.ContainsFunc(es, func(e *agentv1.JournalEntry) bool {
						return e.GetOperationId() == "cut-1" && e.GetOutcome() == agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
					}) {
					t.Fatalf("cut %d: after the start: %v", i, es)
				}
				continue
			}
			var sent []*agentv1.OperationResult
			h.e.ResyncEntries(func(f *agentv1.Frame) error { sent = append(sent, f.GetOperationResult()); return nil })
			h.e.TickHolds(context.Background())
			h.e.TickHolds(context.Background())
			wantHeldDown(t, h, "cut-1")
			if len(sent) != 1 || !sent[0].GetStackStop().GetHeld() || sent[0].GetOperationId() != "cut-1" {
				t.Fatalf("cut %d: sent %v", i, sent)
			}
		}
	}
}

// A stop that failed and was undone, whose hold could not be written any more: the next agent
// start only closes the record.
func TestUndoneRelocateStopIsNotStartedAgain(t *testing.T) {
	ms := momentsOf(t, nil)
	m := ms[len(ms)-1]
	j, err := backup.OpenJournal(m.journal, nil)
	if err != nil {
		t.Fatal(err)
	}
	(&Executor{Journal: j}).journalFinish(TypeStackStop, &agentv1.OperationResult{OperationId: "cut-1",
		Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED})
	h, _ := restart(t, m, false)
	if len(h.f.started) != 0 || h.e.Held("compose:wb10-app") {
		t.Fatalf("started %v, held %t", h.f.started, h.e.Held("compose:wb10-app"))
	}
}

// Held, reported, rolled back and pruned: every later restart leaves the stack down.
func TestRestartAfterRollbackStartsNothing(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	if res, _ := h.do(stopOp("held-1", relocate)); !res.GetStackStop().GetHeld() {
		t.Fatalf("stop %v", res)
	}
	h.e.AckResult("held-1")
	for i := range 3 {
		next := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: j, Poll: time.Millisecond, Stability: time.Millisecond}
		if _, err := next.RecoverAll(context.Background()); err != nil {
			t.Fatal(err)
		}
		next.TickHolds(context.Background())
		wantHeldDown(t, &harness{t: t, f: h.f, e: next}, "held-1")
		if i == 1 { // stack.remove, or a removal by hand, of one container: the rest stays held
			h.f.Remove("wb10-app-job-1")
			relocateNames = slices.DeleteFunc(slices.Clone(relocateNames), func(n string) bool { return strings.Contains(n, "job") })
			defer func() { relocateNames = append(relocateNames, "wb10-app-job-1") }()
		}
	}
	h.f.Remove("wb10-app-web-1")
	h.f.Remove("wb10-app-db-1")
	last := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: j}
	if _, err := last.RecoverAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if last.Held("compose:wb10-app") || len(h.f.started) != 0 {
		t.Fatalf("held %t, started %v", last.Held("compose:wb10-app"), h.f.started)
	}
}

// docker stop of the agent (a node reboot too) does not undo a relocate stop under way.
func TestShutdownDuringRelocateStop(t *testing.T) {
	h := newHarness(t)
	withJournal(t, h)
	holdStack(h)
	shut := make(chan struct{})
	h.f.onStop = func(name string) {
		if name != "wb10-app-web-1" {
			return
		}
		go func() {
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			h.e.Shutdown(ctx)
			close(shut)
		}()
		for !h.e.isStopping() {
			time.Sleep(time.Millisecond)
		}
	}
	res, _ := h.do(stopOp("down-1", relocate))
	<-shut
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !res.GetStackStop().GetHeld() {
		t.Fatalf("result %v", res)
	}
	wantHeldDown(t, h, "down-1")
}

// An in-place stop keeps the guaranteed restart: cut, it is undone.
func TestInPlaceStopCutIsUndone(t *testing.T) {
	h := newHarness(t)
	j := withJournal(t, h)
	holdStack(h)
	var dir string
	h.f.onStop = func(name string) {
		if name == "wb10-app-db-1" {
			dir = t.TempDir()
			if err := os.CopyFS(dir, os.DirFS(j.Dir())); err != nil {
				t.Error(err)
			}
		}
	}
	h.do(stopOp("ip-1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE))
	nj, err := backup.OpenJournal(dir, nil)
	if err != nil {
		t.Fatal(err)
	}
	next := &Executor{API: h.f, Scanner: h.e.Scanner, Journal: nj, Poll: time.Millisecond, Stability: time.Millisecond}
	if _, err := next.RecoverAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if next.Held("compose:wb10-app") || !slices.Equal(h.f.started, []string{"wb10-app-db-1", "wb10-app-web-1"}) {
		t.Fatalf("held %t, started %v", next.Held("compose:wb10-app"), h.f.started)
	}
}

// restore.stack.check in a migration: a local image reaches the arrival node only in the
// pre-copy, and a refused setting must show before that.
func TestStackCheckWithoutTheImage(t *testing.T) {
	check := func(id string, unsafe []string) (*harness, *agentv1.RestoreStackRecreateResult) {
		h := newHarness(t)
		h.f.distErr["docker.io/example/local-app:1"] = errors.New("denied")
		bundle := bundleJSON(t, &BundleCompose{WorkingDir: "/srv/wb10-app", ConfigFiles: []string{"/srv/wb10-app/compose.yaml"},
			Files: composePart(map[string]string{"/srv/wb10-app/compose.yaml": "services: {}\n"},
				map[string]string{"/srv/wb10-app/compose.yaml": "compose"}).Files},
			descContainer("wb10-app-web-1", "example/local-app:1", projectLabels("wb10-app", "web", ""), nil, nil))
		base := dumpAnswer(bundle)
		h.answer = func(s *svcSpec) (*HelperResult, error) {
			if s.req.Action == ActionComposeConfig {
				return &HelperResult{Config: &ComposeModel{Unsafe: unsafe}}, nil
			}
			return base(s)
		}
		res, rej := h.do(&agentv1.Operation{OperationId: id, Type: TypeStackCheck, TypedParams: &agentv1.Operation_RestoreStackCheck{
			RestoreStackCheck: &agentv1.RestoreStackRecreateParams{Repository: repo(), MetaSnapshotId: snap,
				Source: agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES}}})
		if rej != nil {
			t.Fatal(rej)
		}
		return h, res.GetRestoreStackCheck()
	}
	_, r := check("c1", []string{"web: privileged"})
	if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING || !slices.Equal(r.GetUnsafeSettings(), []string{"web: privileged"}) {
		t.Fatalf("unsafe: %v", r)
	}
	h, r := check("c2", nil)
	if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE || len(r.GetImages()) != 1 || len(h.f.created) != 0 {
		t.Fatalf("image: %v", r)
	}
	// The same from the Docker description.
	desc := func(id string, hostConfig map[string]any) *agentv1.RestoreStackRecreateResult {
		h := newHarness(t)
		h.f.distErr["docker.io/example/local-app:1"] = errors.New("denied")
		h.answer = dumpAnswer(bundleJSON(t, nil, descContainer("wb10-app-web-1", "example/local-app:1", projectLabels("wb10-app", "web", ""), hostConfig, nil)))
		res, rej := h.do(&agentv1.Operation{OperationId: id, Type: TypeStackCheck, TypedParams: &agentv1.Operation_RestoreStackCheck{
			RestoreStackCheck: &agentv1.RestoreStackRecreateParams{Repository: repo(), MetaSnapshotId: snap,
				Source: agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION}}})
		if rej != nil || len(h.f.created) != 0 {
			t.Fatalf("%v, created %v", rej, h.f.created)
		}
		return res.GetRestoreStackCheck()
	}
	if r := desc("d1", map[string]any{"NetworkMode": "bridge", "Privileged": true}); r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING || len(r.GetUnsafeSettings()) != 1 {
		t.Fatalf("unsafe description: %v", r)
	}
	if r := desc("d2", nil); r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE || len(r.GetImages()) != 1 {
		t.Fatalf("image, description: %v", r)
	}
}

// A network this agent creates is recorded by its Docker id, also for the next agent run.
func TestCreatedNetworkRecord(t *testing.T) {
	h := newHarness(t)
	h.e.StateDir = t.TempDir()
	res, _ := h.do(&agentv1.Operation{OperationId: "n1", Type: TypeNetworkCreate, TypedParams: &agentv1.Operation_RestoreNetworkCreate{
		RestoreNetworkCreate: &agentv1.RestoreNetworkCreateParams{Name: "wb10-lan"}}})
	if !res.GetRestoreNetworkCreate().GetCreated() {
		t.Fatalf("create %v", res)
	}
	next := &Executor{StateDir: h.e.StateDir}
	if !next.CreatedNetwork("net-wb10-lan") || next.CreatedNetwork("net-other") || next.CreatedNetwork("../restore-ids") {
		t.Fatal("record")
	}
	next.ForgetNetwork("net-wb10-lan")
	if next.CreatedNetwork("net-wb10-lan") {
		t.Fatal("still recorded")
	}
}
