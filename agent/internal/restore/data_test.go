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
func emptyProbe(s *svcSpec) (*HelperResult, error) {
	if s.req.Action == ActionProbe {
		m := map[string]bool{}
		for _, p := range s.req.Probe {
			m[p] = true
		}
		return &HelperResult{Empty: m}, nil
	}
	return &HelperResult{WasEmpty: true, Summary: &RestoreSummary{TotalFiles: 12, FilesRestored: 12, FilesDeleted: 3, TotalBytes: 300014, BytesRestored: 300014}}, nil
}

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
	if len(h.reqs) != 3 {
		t.Fatalf("want probe + 2 restores, got %d", len(h.reqs))
	}
	probe := h.reqs[0]
	if probe.network || probe.req.Repo != nil || !slices.Equal(probe.caps, []string{"DAC_READ_SEARCH"}) ||
		len(probe.mounts) != 1 || !probe.mounts[0].ReadOnly || probe.binds[0] != "/srv/wa10-app/cfg:/probe/1:ro" {
		t.Fatalf("probe spec: %+v", probe)
	}
	v := h.reqs[1]
	if !v.network || v.req.Source != "/data/volumes/wa10-app_db" || v.req.Target != targetMount || v.req.Snapshot != snap ||
		!v.req.AllowNonEmpty || v.mounts[0].Type != mount.TypeVolume || v.mounts[0].Source != "wa10-app_db" || v.mounts[0].ReadOnly ||
		!slices.Equal(v.caps, restoreCaps) {
		t.Fatalf("volume restore spec: %+v %+v", v, v.req)
	}
	if v.req.Repo.Password != "test-only-repository-password" || !strings.Contains(v.req.Repo.ClientPEM, "PRIVATE KEY") ||
		!strings.Contains(v.req.Repo.CAPEM, "CERTIFICATE") {
		t.Fatal("repository access not handed to the helper")
	}
	b := h.reqs[2]
	if b.req.Source != "/data/binds/srv/wa10-app/cfg" || b.binds[0] != "/srv/wa10-app/cfg:"+targetMount {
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
		{"unknown stack", nil, dataOp("r8", "compose:wa10-gone", item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, "a", "b")),
			agentv1.RestoreFailure_RESTORE_FAILURE_STACK_UNKNOWN},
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
		return &HelperResult{Empty: map[string]bool{"/probe/0": true, "/probe/1": false}}, nil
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
				if s.req.Action == ActionProbe {
					return emptyProbe(s)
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
			if len(h.reqs) != 2 {
				t.Fatal("the second item ran after a failure")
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
