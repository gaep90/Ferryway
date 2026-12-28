package migration

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// What stack.remove may touch, and what an agent killed half-way leaves behind.

const heldOp = "op-stop-1"

// heldStack is a stopped stack fw-app under an active relocate hold: a labelled volume, a
// volume with no label and the volume of another project, both external to the Compose file.
func heldStack(t *testing.T) (*harness, *backup.Journal) {
	h := newHarness(t)
	j, err := backup.OpenJournal(t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	h.r.Journal = j
	h.created()
	own := map[string]string{inventory.LabelProject: "fw-app"}
	h.f.AddContainer(dockerfake.Container{ID: dockerfake.ID("web"), Name: "fw-app-web-1", Image: imgWeb, ImageRef: "example/web:1",
		Status: "exited", Labels: own, Networks: map[string][]string{"fw-app_default": nil, "fw-app_shared": nil},
		Mounts: []dockerfake.Mount{{Type: "volume", Name: "fw-app_data", Destination: "/a"}, {Type: "volume", Name: "fw-plain", Destination: "/b"},
			{Type: "volume", Name: "fw-other_data", Destination: "/c"}}}.JSON())
	h.f.AddVolume(dockerfake.Volume("fw-app_data", "local", nil, own))
	h.f.AddVolume(dockerfake.Volume("fw-plain", "local", nil, nil))
	h.f.AddVolume(dockerfake.Volume("fw-other_data", "local", nil, map[string]string{inventory.LabelProject: "fw-other"}))
	net := func(id, name, project string) {
		h.f.AddNetwork([]byte(fmt.Sprintf(`{"Id":%q,"Name":%q,"Driver":"bridge","Labels":{%q:%q},"Containers":{}}`, id, name, inventory.LabelProject, project)))
	}
	net("net-d", "fw-app_default", "fw-app")
	net("net-s", "fw-app_shared", "fw-app")
	hold := `{"purpose":"relocate","state":"held","containers":[{"id":"` + dockerfake.ID("web") + `","name":"fw-app-web-1"}]}`
	if err := j.Create(&backup.Entry{OperationID: heldOp, Kind: restore.TypeStackStop, StackKey: "compose:fw-app", State: "held",
		Hold: json.RawMessage(hold)}); err != nil {
		t.Fatal(err)
	}
	return h, j
}

func removeOp() *agentv1.Operation {
	return &agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		StackKey: "compose:fw-app", HoldOperationId: heldOp, Volumes: []string{"fw-app_data", "fw-plain", "fw-other_data"},
		RemoveProjectNetworks: true}}}
}

func objects(res *agentv1.OperationResult) map[string]string {
	got := map[string]string{}
	for _, o := range res.GetStackRemove().GetObjects() {
		got[o.GetKind()+":"+o.GetName()] = strings.TrimPrefix(o.GetState().String(), "REMOVED_STATE_") + "/" + o.GetReason()
	}
	return got
}

func wantObjects(t *testing.T, res *agentv1.OperationResult, want map[string]string) {
	t.Helper()
	got := objects(res)
	for k, w := range want {
		if got[k] != w {
			t.Errorf("%s: got %q want %q", k, got[k], w)
		}
	}
	if len(got) != len(want) {
		t.Errorf("objects %v, want %v", got, want)
	}
}

func TestStackRemoveStaysInsideTheStack(t *testing.T) {
	h, _ := heldStack(t)
	// A stopped container of another stack joined to one of the project's networks: the Engine
	// does not list it in the network and would let the network go.
	h.f.AddContainer(dockerfake.Container{ID: dockerfake.ID("prx"), Name: "fw-proxy-1", Image: imgWeb, ImageRef: "example/web:1",
		Status: "exited", Networks: map[string][]string{"fw-app_shared": nil}}.JSON())
	res, rej := h.do(removeOp())
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !res.GetStackRemove().GetHoldReleased() {
		t.Fatalf("got %v %v", res, rej)
	}
	wantObjects(t, res, map[string]string{
		"container:fw-app-web-1": "REMOVED/", "volume:fw-app_data": "REMOVED/", "volume:fw-plain": "REMOVED/",
		"volume:fw-other_data": "KEPT/outside_stack", "network:fw-app_default": "REMOVED/", "network:fw-app_shared": "KEPT/attached",
	})
	if slices.Contains(h.f.calls, "rm volume fw-other_data") || slices.Contains(h.f.calls, "rm network net-s") {
		t.Fatalf("calls %v", h.f.calls)
	}
}

// The Engine resolves a name as the start of a network id too: that network is not the one asked.
func TestStackRemoveNetworkByIDPrefix(t *testing.T) {
	h := newHarness(t)
	h.f.AddNetwork([]byte(`{"Id":"cafe","Name":"fw-live","Driver":"bridge","Containers":{}}`))
	h.created("cafe")
	res, _ := h.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		Networks: []string{"cafe"}, MigrationId: "mig-1"}}})
	wantObjects(t, res, map[string]string{"network:cafe": "ALREADY_GONE/"})
	if len(h.f.calls) != 0 {
		t.Fatalf("calls %v", h.f.calls)
	}
}

func copyDir(t *testing.T, from string) string {
	t.Helper()
	to := t.TempDir()
	if err := os.CopyFS(to, os.DirFS(from)); err != nil {
		t.Fatal(err)
	}
	return to
}

// The agent is killed right before each removal in turn. The next start ends the operation as
// interrupted and prunes the hold when its containers are gone; a repeat under a new id then
// removes exactly what is left, the volume known only by a removed container's mounts included.
func TestStackRemoveKilledHalfway(t *testing.T) {
	calls := []string{"rm container " + dockerfake.ID("web"), "rm volume fw-app_data", "rm volume fw-plain", "rm network net-d", "rm network net-s"}
	for i, at := range calls {
		t.Run(fmt.Sprintf("%d_%s", i, strings.Fields(at)[1]), func(t *testing.T) {
			h, j := heldStack(t)
			// Whatever the run does after the cut is undone below: only the journal copied at the
			// cut and the objects removed before it count.
			var cut string
			var doneCalls []string
			h.f.before = func(c string) {
				if c == at {
					cut, doneCalls = copyDir(t, j.Dir()), slices.Clone(h.f.calls)
				}
			}
			if _, rej := h.do(removeOp()); rej != nil {
				t.Fatal(rej)
			}
			if cut == "" {
				t.Fatalf("no %q: %v", at, h.f.calls)
			}
			next, _ := heldStack(t)
			for _, c := range doneCalls {
				next.f.Remove(strings.Fields(c)[2])
			}
			nj, err := backup.OpenJournal(cut, nil)
			if err != nil {
				t.Fatal(err)
			}
			next.r.Journal = nj
			if _, err := next.r.RecoverAll(context.Background()); err != nil {
				t.Fatal(err)
			}
			interrupted := 0
			for _, je := range next.r.ResyncEntries(nil) {
				if je.GetType() == TypeStackRemove && je.GetOutcome() == agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED {
					interrupted++
				}
			}
			if interrupted != 1 || len(next.f.calls) != 0 {
				t.Fatalf("after the restart: %d interrupted, calls %v", interrupted, next.f.calls)
			}
			res, rej := next.do(removeOp())
			if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
				t.Fatalf("repeat %v %v", res, rej)
			}
			if !slices.Equal(append(slices.Clone(doneCalls), next.f.calls...), calls) {
				t.Fatalf("before the cut %v, repeat %v", doneCalls, next.f.calls)
			}
			if o := objects(res); o["volume:fw-other_data"] != "KEPT/outside_stack" {
				t.Fatalf("objects %v", o)
			}
			if next.r.Held("compose:fw-app") {
				t.Fatal("still held")
			}
		})
	}
}

// A repeat after the first run ended (its result was lost) reports what is gone; an object that
// was removed and exists again was made since: it stays.
func TestStackRemoveRepeatKeepsNewObjects(t *testing.T) {
	h, _ := heldStack(t)
	if _, rej := h.do(removeOp()); rej != nil {
		t.Fatal(rej)
	}
	own := map[string]string{inventory.LabelProject: "fw-app"}
	h.f.AddVolume(dockerfake.Volume("fw-app_data", "local", nil, own))
	h.f.AddNetwork([]byte(`{"Id":"net-new","Name":"fw-app_default","Driver":"bridge","Labels":{"` + inventory.LabelProject + `":"fw-app"},"Containers":{}}`))
	n := len(h.f.calls)
	res, rej := h.do(removeOp())
	if rej != nil {
		t.Fatal(rej)
	}
	wantObjects(t, res, map[string]string{"container:fw-app-web-1": "ALREADY_GONE/", "volume:fw-app_data": "KEPT/outside_stack",
		"volume:fw-plain": "ALREADY_GONE/", "volume:fw-other_data": "KEPT/outside_stack", "network:fw-app_default": "KEPT/outside_stack"})
	if len(h.f.calls) != n {
		t.Fatalf("removed again: %v", h.f.calls[n:])
	}
}

// Once the plan is written a cancel does not leave the removal half-way, and the outcome says
// what happened; before it nothing is removed.
func TestStackRemoveCancel(t *testing.T) {
	h, _ := heldStack(t)
	var id string
	h.f.before = func(c string) {
		if strings.HasPrefix(c, "rm container") {
			h.r.Cancel(id)
		}
	}
	op := removeOp()
	id = "op-remove-cancel"
	op.OperationId, op.DeadlineUnixMs = id, time.Now().Add(time.Minute).UnixMilli()
	var res *agentv1.OperationResult
	h.r.Handle(context.Background(), op, func(f *agentv1.Frame) error {
		if r := f.GetOperationResult(); r != nil {
			res = r
		}
		return nil
	})
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(h.f.calls) != 5 {
		t.Fatalf("got %v, calls %v", res, h.f.calls)
	}
	if o := objects(res); o["volume:fw-app_data"] != "REMOVED/" {
		t.Fatalf("objects %v", o)
	}
}

// A removal longer than the operation's time limit goes on to the end (as after a cancel or when
// the agent stops): never "succeeded" with volumes left behind.
func TestStackRemovePastItsTimeLimit(t *testing.T) {
	h, _ := heldStack(t)
	op := removeOp()
	op.GetStackRemove().TimeoutS = 1
	h.f.before = func(c string) {
		if c == "rm volume fw-app_data" {
			time.Sleep(1200 * time.Millisecond)
		}
	}
	res, rej := h.do(op)
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !res.GetStackRemove().GetHoldReleased() {
		t.Fatalf("got %v %v", res, rej)
	}
	if o := objects(res); o["volume:fw-app_data"] != "REMOVED/" || o["volume:fw-plain"] != "REMOVED/" || o["network:fw-app_default"] != "REMOVED/" {
		t.Fatalf("objects %v", o)
	}
}

// What Docker refuses to remove makes the operation fail, with everything else done and listed:
// the central then offers the clean-up again, and the repeat removes what is left.
func TestStackRemoveRefusedByDocker(t *testing.T) {
	h, _ := heldStack(t)
	h.f.volRmEr["fw-plain"] = errors.New("test: engine error")
	res, rej := h.do(removeOp())
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
		res.GetStackRemove().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_DOCKER || res.GetDetail() != "docker: remove_failed: volume fw-plain" {
		t.Fatalf("got %v %v", res, rej)
	}
	wantObjects(t, res, map[string]string{
		"container:fw-app-web-1": "REMOVED/", "volume:fw-app_data": "REMOVED/", "volume:fw-plain": "KEPT/remove_failed",
		"volume:fw-other_data": "KEPT/outside_stack", "network:fw-app_default": "REMOVED/", "network:fw-app_shared": "REMOVED/",
	})
	delete(h.f.volRmEr, "fw-plain")
	res, _ = h.do(removeOp())
	if o := objects(res); res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || o["volume:fw-plain"] != "REMOVED/" {
		t.Fatalf("repeat %v", res)
	}
}

// The containers are gone before the first stack.remove (Portainer deleted its stack): the hold
// still knows the volumes they mounted.
func TestStackRemoveAfterTheContainersAreGone(t *testing.T) {
	h, j := heldStack(t)
	en, err := j.Load(heldOp)
	if err != nil {
		t.Fatal(err)
	}
	en.Hold = json.RawMessage(strings.Replace(string(en.Hold), `"state":"held"`, `"state":"held","volumes":["fw-app_data","fw-other_data","fw-plain"]`, 1))
	if err := j.Save(en); err != nil {
		t.Fatal(err)
	}
	h.f.AddVolume(dockerfake.Volume("fw-stranger", "local", nil, nil))
	h.f.Remove(dockerfake.ID("web"))
	op := removeOp()
	op.GetStackRemove().Volumes = append(op.GetStackRemove().Volumes, "fw-stranger")
	res, rej := h.do(op)
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("got %v %v", res, rej)
	}
	wantObjects(t, res, map[string]string{
		"container:fw-app-web-1": "ALREADY_GONE/", "volume:fw-app_data": "REMOVED/", "volume:fw-plain": "REMOVED/",
		"volume:fw-other_data": "KEPT/outside_stack", "volume:fw-stranger": "KEPT/outside_stack",
		"network:fw-app_default": "REMOVED/", "network:fw-app_shared": "REMOVED/",
	})
}

// A leftover network this agent created that a stopped container of another stack joined since:
// the Engine lists no container in it, and without it that container would not start again.
func TestStackRemoveLeftoverNetworkOfAStoppedStack(t *testing.T) {
	h := newHarness(t)
	h.f.AddNetwork([]byte(`{"Id":"net-px","Name":"fw-proxy","Driver":"bridge","Containers":{}}`))
	h.created("net-px")
	h.f.AddContainer(dockerfake.Container{ID: dockerfake.ID("oth"), Name: "fw-other-web-1", Image: imgWeb, ImageRef: "example/web:1",
		Status: "exited", Networks: map[string][]string{"fw-proxy": nil}}.JSON())
	leftovers := func() *agentv1.Operation {
		return &agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
			Networks: []string{"fw-proxy"}, MigrationId: "mig-1"}}}
	}
	res, _ := h.do(leftovers())
	wantObjects(t, res, map[string]string{"network:fw-proxy": "KEPT/attached"})
	if len(h.f.calls) != 0 {
		t.Fatalf("calls %v", h.f.calls)
	}
	h.f.Remove(dockerfake.ID("oth"))
	res, _ = h.do(leftovers())
	wantObjects(t, res, map[string]string{"network:fw-proxy": "REMOVED/"})
}

// ---------------------------------------------------------------- image.import on a repeat

func TestImportSameImage(t *testing.T) {
	const ref = "example/local-app:1"
	classic, containerd := imgWeb, imgWeb2 // the tar's image, one id per store
	run := func(present string) (*harness, *agentv1.OperationResult) {
		h := newHarness(t)
		h.f.AddImage([]byte(`{"Id":"` + present + `"}`))
		h.f.tags[ref] = present
		// A container of this node uses the reference: a move of the tag would be refused.
		h.f.AddContainer(dockerfake.Container{ID: dockerfake.ID("usr"), Name: "fw-user-1", Image: present, ImageRef: ref}.JSON())
		h.reply = func(s *svcSpec) (*HelperResult, error) {
			return &HelperResult{Bytes: 5, SHA256: strings.Repeat("0", 64), Names: []string{ref}, ImageIDs: []string{classic, containerd}}, nil
		}
		res, rej := h.do(&agentv1.Operation{Type: TypeImageImport, TypedParams: &agentv1.Operation_ImageImport{ImageImport: &agentv1.ImageImportParams{
			Repository: &agentv1.RestoreRepository{Password: "test-only-pw",
				Url: "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/"},
			Platform: "linux/amd64", Images: []*agentv1.ImageImportItem{{SnapshotId: strings.Repeat("5", 64), SourceImageId: classic,
				References: []string{ref}, TarBytes: 5, Sha256: strings.Repeat("0", 64)}}}}})
		if rej != nil {
			t.Fatal(rej)
		}
		return h, res
	}
	for _, id := range []string{classic, containerd} {
		h, res := run(id)
		im := res.GetImageImport().GetImages()[0]
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !im.GetLoaded() || im.GetImageId() != id {
			t.Fatalf("got %s", mustJSON(t, res))
		}
		if h.f.loads != 0 || len(h.probes) != 1 {
			t.Fatalf("loaded again: %d loads, %d helpers", h.f.loads, len(h.probes))
		}
	}
	if _, res := run(imgLocal); res.GetImageImport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_IN_USE {
		t.Fatalf("another image: %s", mustJSON(t, res))
	}
}
