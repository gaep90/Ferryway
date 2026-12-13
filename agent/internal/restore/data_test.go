package restore

import (
	"slices"
	"strings"
	"testing"

	"github.com/moby/moby/api/types/mount"

	"ferryway/agent/internal/dockerfake"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func vol(name string) dockerfake.Mount {
	return dockerfake.Mount{Type: "volume", Name: name, Source: "/var/lib/docker/volumes/" + name + "/_data", Destination: "/data", RW: true}
}

func bindMount(src string) dockerfake.Mount {
	return dockerfake.Mount{Type: "bind", Source: src, Destination: "/cfg", RW: true}
}

func volJSON(name string, opts map[string]string) []byte {
	return dockerfake.Volume(name, "local", opts, map[string]string{"com.docker.compose.project": "wa10-app"})
}

func item(kind agentv1.RestoreItemKind, source, target string) *agentv1.RestoreDataItem {
	return &agentv1.RestoreDataItem{Kind: kind, Source: source, Target: target}
}

func dataOp(id, stackKey string, items ...*agentv1.RestoreDataItem) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeData,
		TypedParams: &agentv1.Operation_RestoreData{RestoreData: &agentv1.RestoreDataParams{
			Repository: repo(), SnapshotId: snap, StackKey: stackKey, Items: items}}}
}

// emptyProbe answers the probe with every target empty and restores successfully.
func emptyProbe(s *svcSpec) (*HelperResult, error) { return defaultAnswer(s) }

func TestDataInPlaceSuccess(t *testing.T) {
	h := newHarness(t)
	h.f.AddContainer(composeContainer("wa10-app", "db", "exited", vol("wa10-app_db"), bindMount("/srv/wa10-app/cfg")).JSON())
	h.f.AddVolume(volJSON("wa10-app_db", nil))
	h.answer = emptyProbe
	op := dataOp("d1", "compose:wa10-app",
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-app_db"),
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/wa10-app/cfg", ""))
	op.GetRestoreData().OverwriteNonempty = true
	res, _ := h.do(op)
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("got %v", res)
	}
	items := res.GetRestoreData().GetItems()
	if len(items) != 2 || !items[0].GetDone() || !items[1].GetDone() || items[0].GetFilesDeleted() != 3 ||
		items[1].GetTarget() != "/srv/wa10-app/cfg" {
		t.Fatalf("items: %v", items)
	}
	if got := h.actions(); !slices.Equal(got, []string{ActionProbe, ActionSources, ActionRestore, ActionRestore}) {
		t.Fatalf("want probe, sources and 2 restores, got %v", got)
	}
	probe := h.reqs[0]
	if probe.network || probe.req.Repo != nil || !slices.Equal(probe.caps, []string{"DAC_READ_SEARCH"}) || len(probe.binds) != 0 ||
		len(probe.mounts) != 2 || probe.mounts[0] != hostRootMount() || !probe.mounts[1].ReadOnly ||
		probe.mounts[1].Source != "wa10-app_db" || !slices.Equal(probe.req.Probe, []string{"/probe/0"}) ||
		!slices.Contains(probe.req.Paths, "/srv/wa10-app/cfg") {
		t.Fatalf("probe spec: %+v %+v", probe, probe.req)
	}
	src := h.reqs[1]
	if !src.network || len(src.mounts)+len(src.binds) != 0 || src.req.Repo == nil ||
		!slices.Equal(src.req.Sources, []string{"/data/volumes/wa10-app_db", "/data/binds/srv/wa10-app/cfg"}) ||
		!slices.Equal(src.req.HostSources, []string{"/data/binds/srv/wa10-app/cfg"}) {
		t.Fatalf("sources spec: %+v %+v", src, src.req)
	}
	v := h.reqs[2]
	if !v.network || v.req.Source != "/data/volumes/wa10-app_db" || v.req.Target != targetMount || v.req.Snapshot != snap ||
		!v.req.AllowNonEmpty || v.mounts[0].Type != mount.TypeVolume || v.mounts[0].Source != "wa10-app_db" || v.mounts[0].ReadOnly ||
		!slices.Equal(v.caps, restoreCaps) {
		t.Fatalf("volume restore spec: %+v %+v", v, v.req)
	}
	if v.req.Repo.Password != "test-only-repository-password" || !strings.Contains(v.req.Repo.ClientPEM, "PRIVATE KEY") ||
		!strings.Contains(v.req.Repo.CAPEM, "CERTIFICATE") {
		t.Fatal("repository access not handed to the helper")
	}
	b := h.reqs[3]
	// A host directory: no MKNOD (device nodes were refused by the sources step anyway).
	if b.req.Source != "/data/binds/srv/wa10-app/cfg" || b.binds[0] != "/srv/wa10-app/cfg:"+targetMount ||
		!slices.Equal(b.caps, restoreHostCaps) {
		t.Fatalf("bind restore spec: %+v %+v", b, b.req)
	}
	if strings.Contains(res.String(), "test-only-repository-password") {
		t.Fatal("password in the result")
	}
}

func TestDataRefusals(t *testing.T) {
	cases := []struct {
		name  string
		setup func(h *harness)
		op    *agentv1.Operation
		want  agentv1.RestoreFailure
	}{
		{"volume missing", nil, dataOp("r1", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "wa10-none")),
			agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_MISSING},
		{"nfs volume", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-nfs", map[string]string{"type": "nfs", "o": "addr=192.0.2.5", "device": ":/export"}))
		}, dataOp("r2", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "wa10-nfs")),
			agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_NOT_LOCAL},
		{"running container", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-app_db", nil))
			h.f.AddContainer(composeContainer("wa10-app", "db", "running", vol("wa10-app_db")).JSON())
		}, dataOp("r3", "compose:wa10-app", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-app_db")),
			agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE},
		{"used outside the stack", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-app_db", nil))
			h.f.AddContainer(composeContainer("wa10-app", "db", "exited", vol("wa10-app_db")).JSON())
			h.f.AddContainer(composeContainer("wa10-other", "x", "exited", vol("wa10-app_db")).JSON())
		}, dataOp("r4", "compose:wa10-app", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-app_db")),
			agentv1.RestoreFailure_RESTORE_FAILURE_USED_OUTSIDE_STACK},
		{"new volume used by a stopped container", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-new", nil))
			h.f.AddContainer(composeContainer("wa10-app", "db", "exited", vol("wa10-new")).JSON())
		}, dataOp("r5", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-new")),
			agentv1.RestoreFailure_RESTORE_FAILURE_USED_OUTSIDE_STACK},
		{"bind on a system path", nil, dataOp("r6", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/var/lib/docker/volumes/x", "")),
			agentv1.RestoreFailure_RESTORE_FAILURE_SYSTEM_PATH},
		{"bind inside a running container's bind", func(h *harness) {
			h.f.AddContainer(composeContainer("wa10-app", "web", "running", bindMount("/srv/wa10-app")).JSON())
		}, dataOp("r7", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/wa10-app/cfg", "")),
			agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE},
		{"unknown stack", nil, dataOp("r8", "container:wa10-gone", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "b")),
			agentv1.RestoreFailure_RESTORE_FAILURE_STACK_UNKNOWN},
		{"volume of another stack", func(h *harness) {
			h.f.AddVolume(dockerfake.Volume("wa10-other_db", "local", nil, map[string]string{"com.docker.compose.project": "wa10-other"}))
			h.f.AddContainer(composeContainer("wa10-app", "db", "exited", vol("wa10-app_db")).JSON())
		}, dataOp("r10", "compose:wa10-app", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-other_db")),
			agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_OUTSIDE_STACK},
		{"bind-backed device under a running container's bind", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-bb", map[string]string{"type": "none", "o": "bind", "device": "/srv/wa10-app/db"}))
			h.f.AddContainer(composeContainer("wa10-web", "web", "running", bindMount("/srv/wa10-app")).JSON())
		}, dataOp("r11", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-bb", "wa10-bb")),
			agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE},
		{"bind under a running container's bind-backed volume", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-bb", map[string]string{"o": "bind", "device": "/srv/wa10-app"}))
			h.f.AddContainer(composeContainer("wa10-web", "web", "running", vol("wa10-bb")).JSON())
		}, dataOp("r12", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/wa10-app/cfg", "")),
			agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE},
		{"bind-backed volume on a system path", func(h *harness) {
			h.f.AddVolume(volJSON("wa10-bb", map[string]string{"type": "none", "o": "bind", "device": "/etc"}))
		}, dataOp("r9", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "wa10-bb")),
			agentv1.RestoreFailure_RESTORE_FAILURE_SYSTEM_PATH},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			h := newHarness(t)
			if c.setup != nil {
				c.setup(h)
			}
			h.answer = emptyProbe
			res, rej := h.do(c.op)
			if rej != nil {
				t.Fatalf("rejected: %v", rej)
			}
			if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || res.GetRestoreData().GetFailure() != c.want {
				t.Fatalf("got %v, want %v", res, c.want)
			}
			if len(h.reqs) != 0 {
				t.Fatalf("a service container ran: %d", len(h.reqs))
			}
		})
	}
}

func TestDataNotEmptyNeedsConfirmation(t *testing.T) {
	h := newHarness(t)
	h.f.AddVolume(volJSON("wa10-a", nil))
	h.f.AddVolume(volJSON("wa10-b", nil))
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		r, _ := defaultAnswer(s)
		r.Empty["/probe/1"] = false
		return r, nil
	}
	res, _ := h.do(dataOp("n1", "",
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "x", "wa10-a"),
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "y", "wa10-b")))
	if res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_NOT_EMPTY ||
		!strings.Contains(res.GetDetail(), "volume wa10-b") || strings.Contains(res.GetDetail(), "wa10-a") {
		t.Fatalf("got %v", res)
	}
	items := res.GetRestoreData().GetItems()
	if !items[0].GetWasEmpty() || items[1].GetWasEmpty() || items[0].GetDone() {
		t.Fatalf("items: %v", items)
	}
	if len(h.reqs) != 1 {
		t.Fatal("restore ran without the confirmation")
	}
}

// Mode 3 confirms target by target: only an item with its own flag may be non-empty.
func TestDataNotEmptyConfirmedPerItem(t *testing.T) {
	run := func(flagged string) (*agentv1.OperationResult, *harness) {
		h := newHarness(t)
		h.f.AddVolume(volJSON("wa10-a", nil))
		h.f.AddVolume(volJSON("wa10-b", nil))
		h.answer = func(s *svcSpec) (*HelperResult, error) {
			r, err := defaultAnswer(s)
			if r != nil && r.Empty != nil {
				r.Empty["/probe/1"] = false
			}
			return r, err
		}
		a := item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-a", "wa10-a")
		b := item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-b", "wa10-b")
		a.OverwriteNonempty, b.OverwriteNonempty = flagged == "wa10-a", flagged == "wa10-b"
		res, _ := h.do(dataOp("p1", "", a, b))
		return res, h
	}
	res, h := run("wa10-a")
	if res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_NOT_EMPTY ||
		!strings.Contains(res.GetDetail(), "volume wa10-b") || len(h.reqs) != 1 {
		t.Fatalf("an unconfirmed non-empty target was not refused: %v", res)
	}
	res, h = run("wa10-b")
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("got %v", res)
	}
	var allowed []bool
	for _, r := range h.reqs {
		if r.req.Action == ActionRestore {
			allowed = append(allowed, r.req.AllowNonEmpty)
		}
	}
	if !slices.Equal(allowed, []bool{false, true}) {
		t.Fatalf("AllowNonEmpty per target: %v", allowed)
	}
}

func TestDataHelperFailures(t *testing.T) {
	cases := map[string]agentv1.RestoreFailure{
		HErrSourceMissing: agentv1.RestoreFailure_RESTORE_FAILURE_SOURCE_MISSING,
		HErrRepository:    agentv1.RestoreFailure_RESTORE_FAILURE_REPOSITORY,
		HErrRestic:        agentv1.RestoreFailure_RESTORE_FAILURE_RESTIC,
		HErrNotDir:        agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH,
		HErrRootFix:       agentv1.RestoreFailure_RESTORE_FAILURE_HELPER,
	}
	for code, want := range cases {
		t.Run(code, func(t *testing.T) {
			h := newHarness(t)
			h.f.AddVolume(volJSON("wa10-a", nil))
			h.f.AddVolume(volJSON("wa10-b", nil))
			h.answer = func(s *svcSpec) (*HelperResult, error) {
				if s.req.Action != ActionRestore {
					return defaultAnswer(s)
				}
				return &HelperResult{Error: code, ExitCode: 1, ResticErrors: []string{"Fatal: example"}}, nil
			}
			res, _ := h.do(dataOp("h-"+code, "",
				item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "x", "wa10-a"),
				item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "y", "wa10-b")))
			d := res.GetRestoreData()
			if d.GetFailure() != want || d.GetItems()[0].GetFailure() != want || d.GetItems()[0].GetResticExitCode() != 1 {
				t.Fatalf("got %v", res)
			}
			if !d.GetItems()[0].GetWriteStarted() || d.GetItems()[1].GetWriteStarted() {
				t.Fatalf("write_started: only the item restic ran for: %v", d.GetItems())
			}
			if got := h.actions(); !slices.Equal(got, []string{ActionProbe, ActionSources, ActionRestore}) {
				t.Fatalf("the second item ran after a failure: %v", got)
			}
			if strings.Contains(res.GetDetail(), "Fatal") {
				t.Fatal("restic's message reached the detail")
			}
		})
	}
}

func TestDataValidation(t *testing.T) {
	bad := []*agentv1.Operation{
		dataOp("v1", ""),
		dataOp("v2", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "relative/path", "")),
		dataOp("v3", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/a:b", "")),
		dataOp("v4", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/a", "/srv/b")),
		dataOp("v5", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/a", ""), item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/a/b", "")),
		dataOp("v6", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "b"), item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "c", "b")),
		dataOp("v7", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "../a", "b")),
		dataOp("v8", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_UNSPECIFIED, "a", "b")),
		dataOp("v9", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/../etc", "")),
	}
	short := dataOp("v10", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "b"))
	short.GetRestoreData().SnapshotId = "latest"
	bad = append(bad, short)
	for _, op := range bad {
		if err := validateData(op); err == nil {
			t.Errorf("%s accepted", op.GetOperationId())
		}
	}
}

// probeWith answers the probe with the given path infos (others: plain empty dirs).
func probeWith(infos map[string]PathInfo, notEmpty ...string) func(s *svcSpec) (*HelperResult, error) {
	return func(s *svcSpec) (*HelperResult, error) {
		r, err := defaultAnswer(s)
		if s.req.Action == ActionProbe {
			for p, i := range infos {
				if _, ok := r.Paths[p]; ok {
					r.Paths[p] = i
				}
			}
			for _, p := range notEmpty {
				r.Empty[p] = false
			}
		}
		return r, err
	}
}

func TestDataRealPaths(t *testing.T) {
	bind := func(id, path string) *agentv1.Operation {
		op := dataOp(id, "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, path, ""))
		op.GetRestoreData().OverwriteNonempty = true
		return op
	}
	t.Run("symlink in the target", func(t *testing.T) {
		h := newHarness(t)
		h.answer = probeWith(map[string]PathInfo{"/srv/wa10-app/cfg": {Real: "/etc/wa10", Symlink: true, Exists: true, Dir: true}})
		res, _ := h.do(bind("s1", "/srv/wa10-app/cfg"))
		if res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH {
			t.Fatalf("got %v", res)
		}
		if got := h.actions(); !slices.Equal(got, []string{ActionProbe}) {
			t.Fatalf("ran %v", got)
		}
	})
	t.Run("a file", func(t *testing.T) {
		h := newHarness(t)
		h.answer = probeWith(map[string]PathInfo{"/srv/wa10-app/cfg": {Real: "/srv/wa10-app/cfg", Exists: true}})
		if res, _ := h.do(bind("s2", "/srv/wa10-app/cfg")); res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("running container binds a symlink to the target", func(t *testing.T) {
		h := newHarness(t)
		h.f.AddContainer(composeContainer("wa10-web", "web", "running", bindMount("/srv/wa10-link")).JSON())
		h.answer = probeWith(map[string]PathInfo{"/srv/wa10-link": {Real: "/srv/wa10-x", Symlink: true, Exists: true, Dir: true}})
		res, _ := h.do(bind("s3", "/srv/wa10-x/data"))
		if res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE || !strings.Contains(res.GetDetail(), "wa10-web-web-1") {
			t.Fatalf("got %v", res)
		}
		if got := h.actions(); !slices.Equal(got, []string{ActionProbe}) {
			t.Fatalf("ran %v", got)
		}
	})
	t.Run("missing bind folder is empty and not created by the checks", func(t *testing.T) {
		h := newHarness(t)
		h.answer = probeWith(map[string]PathInfo{"/srv/wa10-new": {Real: "/srv/wa10-new", Empty: true}})
		res, _ := h.do(dataOp("s4", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/wa10-new", "")))
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !res.GetRestoreData().GetItems()[0].GetWasEmpty() {
			t.Fatalf("got %v", res)
		}
		for _, s := range h.reqs[:2] {
			if len(s.binds) != 0 {
				t.Fatalf("%s used a legacy bind (creates the folder): %v", s.req.Action, s.binds)
			}
		}
	})
}

func TestDataSourcesCheckedBeforeWriting(t *testing.T) {
	h := newHarness(t)
	h.f.AddVolume(volJSON("wa10-a", nil))
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		if s.req.Action == ActionSources {
			return &HelperResult{Error: HErrSourceMissing, What: "/data/binds/srv/wa10-b"}, nil
		}
		return defaultAnswer(s)
	}
	res, _ := h.do(dataOp("m1", "",
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-a", "wa10-a"),
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, "/srv/wa10-b", "")))
	d := res.GetRestoreData()
	if d.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_SOURCE_MISSING || d.GetItems()[1].GetFailure() != d.GetFailure() ||
		res.GetDetail() != "source_missing: /data/binds/srv/wa10-b" {
		t.Fatalf("got %v", res)
	}
	if got := h.actions(); !slices.Equal(got, []string{ActionProbe, ActionSources}) {
		t.Fatalf("ran %v", got)
	}
	for _, it := range d.GetItems() {
		if it.GetWriteStarted() {
			t.Fatalf("nothing was written, yet %v", it)
		}
	}
}

// A restic stopped mid-write (a cancel) reports no counts: write_started still tells the
// item apart from those never reached.
func TestDataCancelledMidWriteMarksTheItem(t *testing.T) {
	h := newHarness(t)
	h.f.AddVolume(volJSON("wa10-a", nil))
	h.f.AddVolume(volJSON("wa10-b", nil))
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		if s.req.Action == ActionRestore {
			return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "stopped")
		}
		return defaultAnswer(s)
	}
	res, _ := h.do(dataOp("c1", "",
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "x", "wa10-a"),
		item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "y", "wa10-b")))
	items := res.GetRestoreData().GetItems()
	if len(items) != 2 || !items[0].GetWriteStarted() || items[0].GetFilesRestored() != 0 || items[0].GetDone() ||
		items[1].GetWriteStarted() {
		t.Fatalf("items: %v", items)
	}
}

func TestDataStackTie(t *testing.T) {
	t.Run("compose stack stopped through Portainer: labelled volume", func(t *testing.T) {
		h := newHarness(t)
		h.f.AddVolume(volJSON("wa10-app_db", nil)) // labelled wa10-app, no container left
		op := dataOp("t1", "compose:wa10-app", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-old_db", "wa10-app_db"))
		op.GetRestoreData().OverwriteNonempty = true
		h.answer = probeWith(nil, "/probe/0")
		if res, _ := h.do(op); res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("no stack: overwrite only the copy's own name", func(t *testing.T) {
		h := newHarness(t)
		h.f.AddVolume(volJSON("wa10-x", nil))
		op := dataOp("t2", "", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "wa10-app_db", "wa10-x"))
		op.GetRestoreData().OverwriteNonempty = true
		h.answer = probeWith(nil, "/probe/0")
		res, _ := h.do(op)
		if res.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_OUTSIDE_STACK {
			t.Fatalf("got %v", res)
		}
		// Empty: a new volume of mode 2 is fine.
		h.answer = nil
		op.OperationId = "t3"
		if res, _ := h.do(op); res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("got %v", res)
		}
	})
}
