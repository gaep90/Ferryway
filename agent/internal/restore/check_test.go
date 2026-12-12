package restore

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	"github.com/moby/moby/api/types/mount"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// restore.stack.check: the checks of the Compose recreate, nothing written or created.
func TestStackCheckWritesNothing(t *testing.T) {
	files := map[string]string{
		"/srv/wb10-app/compose.yaml": "services: {}\n",
		"/srv/wb10-app/.env":         "GREETING=test-only-value\n",
	}
	roles := map[string]string{"/srv/wb10-app/compose.yaml": "compose", "/srv/wb10-app/.env": "dotenv"}
	h := newHarness(t)
	h.f.present["busybox:1.37"] = true
	bundle := bundleJSON(t, &BundleCompose{WorkingDir: "/srv/wb10-app", ConfigFiles: []string{"/srv/wb10-app/compose.yaml"},
		Files: composePart(files, roles).Files},
		descContainer("wb10-app-web-1", "busybox:1.37", projectLabels("wb10-app", "web", ""), nil, nil))
	base := dumpAnswer(bundle)
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		if s.req.Action == ActionWriteFiles {
			if !s.req.DryRun {
				t.Fatal("files written by a check")
			}
			return &HelperResult{Differ: []string{"/srv/wb10-app/.env"}, Unchanged: []string{"/srv/wb10-app/compose.yaml"}}, nil
		}
		if s.req.Action == ActionComposeUp {
			t.Fatal("compose up by a check")
		}
		return base(s)
	}
	op := func(id string, confirm bool) *agentv1.Operation {
		return &agentv1.Operation{OperationId: id, Type: TypeStackCheck, TypedParams: &agentv1.Operation_RestoreStackCheck{
			RestoreStackCheck: &agentv1.RestoreStackRecreateParams{Repository: repo(), MetaSnapshotId: snap,
				Source: agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES, ConfirmOverwriteFiles: confirm}}}
	}
	res, _ := h.do(op("k1", false))
	r := res.GetRestoreStackCheck()
	if r == nil || r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_FILES_DIFFER ||
		!slices.Equal(r.GetFilesDiffer(), []string{"/srv/wb10-app/.env"}) {
		t.Fatalf("check: %v", res)
	}
	var write, cfg *svcSpec
	for _, s := range h.reqs {
		switch s.req.Action {
		case ActionWriteFiles:
			write = s
		case ActionComposeConfig:
			cfg = s
		}
	}
	// The existing root is mounted read-only with the mount API (never a legacy bind that
	// would create it); the model is read from a copy in tmpfs at the same paths.
	if write == nil || len(write.binds) != 0 || len(write.mounts) != 1 || !write.mounts[0].ReadOnly ||
		write.mounts[0].Type != mount.TypeBind || write.mounts[0].Source != "/srv/wb10-app" {
		t.Fatalf("write spec: %+v", write)
	}
	if cfg == nil || !cfg.req.TmpCopy || !slices.Equal(cfg.tmpfs, []string{"/srv/wb10-app"}) || len(cfg.mounts) != 0 ||
		len(cfg.binds) != 0 || len(cfg.req.Files) != 2 {
		t.Fatalf("config spec: %+v %+v", cfg, cfg.req)
	}
	opts, err := h.e.createOptions(ownFrom(t, h), cfg)
	if err != nil || opts.HostConfig.Tmpfs["/srv/wb10-app"] == "" {
		t.Fatalf("tmpfs not in the container options: %v %v", opts.HostConfig.Tmpfs, err)
	}
	// With the confirmation the same check passes; nothing was created on the node.
	res, _ = h.do(op("k2", true))
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("confirmed check: %v", res)
	}
	if len(h.f.created) != 0 || len(h.f.started) != 0 {
		t.Fatalf("containers created by a check: %v %v", h.f.created, h.f.started)
	}
}

func TestHelperWriteFilesDryRun(t *testing.T) {
	root := t.TempDir()
	other := filepath.Join(root, ".env")
	_ = os.WriteFile(other, []byte("A=1\n"), 0o640)
	newFile := filepath.Join(root, "compose.yaml")
	files := []HelperFile{{Path: other, Content: []byte("A=2\n"), Mode: 0o600}, {Path: newFile, Content: []byte("services: {}\n"), Mode: 0o644}}
	res, _, _ := runHelperMain(t, "/nonexistent", &HelperRequest{Action: ActionWriteFiles, Roots: []string{root}, Files: files, DryRun: true})
	if res.Error != "" || !slices.Equal(res.Differ, []string{other}) || !slices.Equal(res.Written, []string{newFile}) {
		t.Fatalf("got %+v", res)
	}
	if b, _ := os.ReadFile(other); string(b) != "A=1\n" {
		t.Fatal("dry run changed a file")
	}
	if _, err := os.Stat(newFile); err == nil {
		t.Fatal("dry run wrote a file")
	}
}

func TestHelperComposeConfigTmpCopy(t *testing.T) {
	root := filepath.Join(t.TempDir(), "srv", "wb10-app") // stands for the tmpfs mount
	dir := t.TempDir()
	bin := fakeBin(t, dir, `cat `+root+`/compose.yaml > `+dir+`/seen; echo '{"services":{}}'`)
	req := &HelperRequest{Action: ActionComposeConfig, TmpCopy: true, Roots: []string{root},
		Files:   []HelperFile{{Path: root + "/compose.yaml", Content: []byte("services: {}\n"), Mode: 0o644}},
		Compose: &HelperCompose{Project: "wb10-app", WorkingDir: root, ConfigFiles: []string{root + "/compose.yaml"}}}
	res, _, _ := runHelperMain(t, bin, req)
	if res.Error != "" || res.Config == nil {
		t.Fatalf("got %+v", res)
	}
	if b, _ := os.ReadFile(filepath.Join(dir, "seen")); string(b) != "services: {}\n" {
		t.Fatalf("compose did not read the copy: %q", b)
	}
	// A file outside the tmpfs roots is refused.
	req.Files = []HelperFile{{Path: "/etc/wb10-elsewhere", Content: []byte("x")}}
	res, _, _ = runHelperMain(t, bin, req)
	if res.Error != HErrInvalid {
		t.Fatalf("got %+v", res)
	}
}
