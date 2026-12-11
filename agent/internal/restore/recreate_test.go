package restore

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/mount"

	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func recreateOp(id string, source agentv1.RestoreDefinitionSource) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeStackRecreate,
		TypedParams: &agentv1.Operation_RestoreStackRecreate{RestoreStackRecreate: &agentv1.RestoreStackRecreateParams{
			Repository: repo(), MetaSnapshotId: snap, Source: source, HealthTimeoutS: 1}}}
}

func imagesOp(id string, pull bool) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeImagesCheck,
		TypedParams: &agentv1.Operation_RestoreImagesCheck{RestoreImagesCheck: &agentv1.RestoreImagesCheckParams{
			Repository: repo(), MetaSnapshotId: snap, Pull: pull}}}
}

// dumpAnswer answers the dump with a bundle and the other actions with success.
func dumpAnswer(bundle []byte) func(s *svcSpec) (*HelperResult, error) {
	return func(s *svcSpec) (*HelperResult, error) {
		switch s.req.Action {
		case ActionDump:
			return &HelperResult{Content: bundle}, nil
		case ActionWriteFiles:
			var w []string
			for _, f := range s.req.Files {
				w = append(w, f.Path)
			}
			return &HelperResult{Written: w}, nil
		}
		return defaultAnswer(s)
	}
}

func projectLabels(p, service, dependsOn string) map[string]string {
	return map[string]string{inventory.LabelProject: p, inventory.LabelService: service, inventory.LabelDependsOn: dependsOn,
		inventory.LabelOneoff: "False"}
}

func TestImagesCheck(t *testing.T) {
	h := newHarness(t)
	h.answer = dumpAnswer(bundleJSON(t, nil,
		descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil),
		descContainer("wa10-app-db-1", "registry.example.test/db:2", projectLabels("wa10-app", "db", ""), nil, nil),
		descContainer("wa10-app-job-1", "wa10-built:local", projectLabels("wa10-app", "job", ""), nil, nil),
		descContainer("wa10-app-priv-1", "registry.example.test/private:1", projectLabels("wa10-app", "priv", ""), nil, nil)))
	h.f.present["busybox:1.37"] = true
	h.f.imageIDs["busybox:1.37"] = "sha256:" + strings.Repeat("34", 32) // the copy recorded 12..12
	h.f.pullErr["docker.io/library/wa10-built:local"] = notFoundErr("pull access denied, repository does not exist")
	h.f.pullErr["registry.example.test/private:1"] = fmt.Errorf("unauthorized: %w", cerrdefs.ErrUnauthenticated)
	res, _ := h.do(imagesOp("i1", true))
	r := res.GetRestoreImagesCheck()
	if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE {
		t.Fatalf("got %v", res)
	}
	states := map[string]string{}
	for _, im := range r.GetImages() {
		states[im.GetReference()] = im.GetState().String() + "/" + im.GetReason()
	}
	want := map[string]string{
		"busybox:1.37":                    "RESTORE_IMAGE_STATE_PRESENT/",
		"registry.example.test/db:2":      "RESTORE_IMAGE_STATE_PULLED/",
		"wa10-built:local":                "RESTORE_IMAGE_STATE_UNAVAILABLE/not_found",
		"registry.example.test/private:1": "RESTORE_IMAGE_STATE_UNAVAILABLE/unauthorized",
	}
	for k, v := range want {
		if states[k] != v {
			t.Errorf("%s: %s, want %s", k, states[k], v)
		}
	}
	for _, im := range r.GetImages() {
		if im.GetDiffersFromCopy() != (im.GetReference() == "busybox:1.37") {
			t.Errorf("%s: differs_from_copy %v", im.GetReference(), im.GetDiffersFromCopy())
		}
	}
	dump := h.reqs[0]
	if dump.req.Action != ActionDump || dump.req.DumpPath != BundlePath || dump.req.Snapshot != snap || !dump.network {
		t.Fatalf("dump spec: %+v", dump.req)
	}
	// Check only: the registry is asked, nothing is pulled.
	h2 := newHarness(t)
	h2.answer = dumpAnswer(bundleJSON(t, nil, descContainer("wa10-one", "registry.example.test/db:2", nil, nil, nil)))
	res, _ = h2.do(imagesOp("i2", false))
	if res.GetRestoreImagesCheck().GetImages()[0].GetState() != agentv1.RestoreImageState_RESTORE_IMAGE_STATE_PULLABLE || len(h2.f.pulled) != 0 {
		t.Fatalf("got %v", res)
	}
}

func TestDefinitionMissingOrInvalid(t *testing.T) {
	h := newHarness(t)
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		return &HelperResult{Error: HErrSourceMissing, What: BundlePath}, nil
	}
	res, _ := h.do(imagesOp("m1", false))
	if res.GetRestoreImagesCheck().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING {
		t.Fatalf("got %v", res)
	}
	h.answer = dumpAnswer([]byte(`{"format":2}`))
	res, _ = h.do(imagesOp("m2", false))
	if res.GetRestoreImagesCheck().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID {
		t.Fatalf("got %v", res)
	}
}

func TestRecreateFromDescription(t *testing.T) {
	h := newHarness(t)
	h.f.AddNetwork(dockerfake.Network("net-back", "wa10-app_back", "bridge", nil, nil, nil))
	h.f.AddVolume(volJSON("wa10-app_db", nil))
	for _, ref := range []string{"busybox:1.37"} {
		h.f.present[ref] = true
	}
	nets := map[string]any{"wa10-app_back": map[string]any{"Aliases": []string{"db"}, "IPAMConfig": map[string]any{"IPv4Address": "198.51.100.10"}}}
	h.answer = dumpAnswer(bundleJSON(t, nil,
		descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", "db:service_healthy:false"),
			map[string]any{"NetworkMode": "wa10-app_back"}, map[string]any{"wa10-app_back": map[string]any{}}),
		descContainer("wa10-app-side-1", "busybox:1.37", projectLabels("wa10-app", "side", ""),
			map[string]any{"NetworkMode": "container:wa10-app-web-1"}, nil),
		descContainer("wa10-app-db-1", "busybox:1.37", projectLabels("wa10-app", "db", ""),
			map[string]any{"NetworkMode": "wa10-app_back", "Mounts": []any{map[string]any{"Type": "volume", "Source": "wa10-app_db", "Target": "/data"}},
				"RestartPolicy": map[string]any{"Name": "always"}}, nets),
		descContainer("wa10-app-init-1", "busybox:1.37", map[string]string{inventory.LabelProject: "wa10-app", inventory.LabelService: "init",
			inventory.LabelOneoff: "True"}, nil, nil)))
	h.f.startedHealth["wa10-app-db-1"] = "healthy"
	res, _ := h.do(recreateOp("r1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
	r := res.GetRestoreStackRecreate()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetStackKey() != "compose:wa10-app" {
		t.Fatalf("got %v", res)
	}
	var created []string
	for _, c := range h.f.created {
		created = append(created, c.Name)
	}
	// db before web (depends_on), web before side (network namespace), init created too.
	if !slices.Equal(created, []string{"wa10-app-db-1", "wa10-app-init-1", "wa10-app-web-1", "wa10-app-side-1"}) {
		t.Fatalf("create order: %v", created)
	}
	if !slices.Equal(h.f.started, []string{"wa10-app-db-1", "wa10-app-web-1", "wa10-app-side-1"}) {
		t.Fatalf("start order (one-off not started): %v", h.f.started)
	}
	db := h.f.created[0]
	if db.Config.Image != "busybox:1.37" || db.HostConfig.RestartPolicy.Name != "always" ||
		db.NetworkingConfig.EndpointsConfig["wa10-app_back"].IPAMConfig.IPv4Address.String() != "198.51.100.10" {
		t.Fatalf("db create: %+v", db)
	}
	if side := h.f.created[3]; side.NetworkingConfig != nil {
		t.Fatal("a container in another container's namespace gets no endpoints")
	}
	if len(r.GetContainers()) != 3 || !r.GetContainers()[0].GetUp() {
		t.Fatalf("states: %v", r.GetContainers())
	}
}

func TestRecreatePreconditions(t *testing.T) {
	desc := func(t *testing.T) []byte {
		return bundleJSON(t, nil, descContainer("wa10-app-db-1", "busybox:1.37", projectLabels("wa10-app", "db", ""),
			map[string]any{"NetworkMode": "wa10-app_back", "Binds": []string{"wa10-app_db:/data", "/srv/wa10/x:/x"}}, nil))
	}
	t.Run("stack exists", func(t *testing.T) {
		h := newHarness(t)
		h.f.AddContainer(composeContainer("wa10-app", "db", "exited").JSON())
		h.answer = dumpAnswer(desc(t))
		res, _ := h.do(recreateOp("s1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_STACK_EXISTS || !slices.Contains(r.GetConflicts(), "wa10-app-db-1") {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("image unavailable", func(t *testing.T) {
		h := newHarness(t)
		h.f.distErr["docker.io/library/busybox:1.37"] = errors.New("dial tcp: i/o timeout")
		h.answer = dumpAnswer(desc(t))
		res, _ := h.do(recreateOp("s2", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE || r.GetImages()[0].GetReason() != "unreachable" || len(h.f.created) != 0 {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("network missing", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		h.answer = dumpAnswer(desc(t))
		res, _ := h.do(recreateOp("s3", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		if res.GetRestoreStackRecreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_NETWORK_MISSING || len(h.f.created) != 0 {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("volume missing", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		h.f.AddNetwork(dockerfake.Network("net-back", "wa10-app_back", "bridge", nil, nil, nil))
		h.answer = dumpAnswer(desc(t))
		res, _ := h.do(recreateOp("s4", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_MISSING || !slices.Equal(r.GetConflicts(), []string{"volume wa10-app_db"}) {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("not healthy", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		h.f.AddNetwork(dockerfake.Network("net-back", "wa10-app_back", "bridge", nil, nil, nil))
		h.f.AddVolume(volJSON("wa10-app_db", nil))
		h.f.startedHealth["wa10-app-db-1"] = "unhealthy"
		h.answer = dumpAnswer(desc(t))
		res, _ := h.do(recreateOp("s5", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY || r.GetContainers()[0].GetHealth() != "unhealthy" {
			t.Fatalf("got %v", res)
		}
	})
}

func composePart(files map[string]string, roles map[string]string, missing ...string) *BundleCompose {
	c := &BundleCompose{WorkingDir: "/srv/wa10-app", ConfigFiles: []string{"/srv/wa10-app/compose.yaml"}, MissingFiles: missing}
	var paths []string
	for p := range files {
		paths = append(paths, p)
	}
	slices.Sort(paths)
	for _, p := range paths {
		c.Files = append(c.Files, BundleFile{Path: p, Role: roles[p], ContentB64: base64.StdEncoding.EncodeToString([]byte(files[p]))})
	}
	return c
}

func TestRecreateCompose(t *testing.T) {
	files := map[string]string{
		"/srv/wa10-app/compose.yaml": "services: {}\n",
		"/srv/wa10-app/.env":         "GREETING=test-only-value\n",
		"/opt/wa10-shared/app.env":   "X=1\n",
	}
	roles := map[string]string{"/srv/wa10-app/compose.yaml": "compose", "/srv/wa10-app/.env": "dotenv", "/opt/wa10-shared/app.env": "service_env_file"}
	h := newHarness(t)
	h.f.present["busybox:1.37"] = true
	bundle := bundleJSON(t, composePart(files, roles),
		descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil))
	base := dumpAnswer(bundle)
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		if s.req.Action == ActionComposeUp {
			// Compose created the project's container.
			c := composeContainer("wa10-app", "web", "running")
			h.f.AddContainer(c.JSON())
		}
		return base(s)
	}
	op := recreateOp("c1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES)
	res, _ := h.do(op)
	r := res.GetRestoreStackRecreate()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(r.GetFilesWritten()) != 3 {
		t.Fatalf("got %v", res)
	}
	if got := h.actions(); !slices.Equal(got, []string{ActionDump, ActionProbe, ActionWriteFiles, ActionComposeConfig, ActionComposeUp}) {
		t.Fatalf("actions: %v", got)
	}
	probe, write, cfg, up := h.reqs[1], h.reqs[2], h.reqs[3], h.reqs[4]
	if !slices.Equal(probe.req.Paths, []string{"/opt/wa10-shared", "/srv/wa10-app"}) || len(probe.binds) != 0 || probe.network {
		t.Fatalf("roots probe: %+v %+v", probe, probe.req)
	}
	if cfg.network || len(cfg.binds) != 0 || len(cfg.mounts) != 2 || !cfg.mounts[0].ReadOnly || cfg.req.Compose.Project != "wa10-app" ||
		slices.ContainsFunc(cfg.mounts, func(m mount.Mount) bool { return m.Target == dockerSocket }) {
		t.Fatalf("config spec: %+v", cfg)
	}
	if write.req.Action != ActionWriteFiles || write.network || write.req.Repo != nil ||
		!slices.Equal(write.req.Roots, []string{"/opt/wa10-shared", "/srv/wa10-app"}) ||
		!slices.Equal(write.binds, []string{"/opt/wa10-shared:/opt/wa10-shared", "/srv/wa10-app:/srv/wa10-app"}) {
		t.Fatalf("write spec: %+v %+v", write, write.req)
	}
	modes := map[string]uint32{}
	for _, f := range write.req.Files {
		modes[f.Path] = f.Mode
	}
	if modes["/srv/wa10-app/compose.yaml"] != 0o644 || modes["/srv/wa10-app/.env"] != 0o600 || modes["/opt/wa10-shared/app.env"] != 0o600 {
		t.Fatalf("modes: %v", modes)
	}
	if up.req.Action != ActionComposeUp || up.network || up.req.Compose.Project != "wa10-app" || up.req.Compose.WorkingDir != "/srv/wa10-app" {
		t.Fatalf("compose spec: %+v", up.req.Compose)
	}
	if up.mounts[0].Source != "/run/docker.sock" || up.mounts[0].Target != dockerSocket || !up.mounts[1].ReadOnly || up.mounts[1].Type != mount.TypeBind {
		t.Fatalf("compose mounts: %+v", up.mounts)
	}
	if strings.Contains(res.String(), "test-only-value") {
		t.Fatal("file content in the result")
	}
}

func TestRecreateComposeRefusals(t *testing.T) {
	files := map[string]string{"/srv/wa10-app/compose.yaml": "services: {}\n"}
	roles := map[string]string{"/srv/wa10-app/compose.yaml": "compose"}
	t.Run("definition moved", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		h.answer = dumpAnswer(bundleJSON(t, composePart(files, roles, "/srv/wa10-app/compose.override.yaml"),
			descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil)))
		res, _ := h.do(recreateOp("x1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES))
		if res.GetRestoreStackRecreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("files differ", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		base := dumpAnswer(bundleJSON(t, composePart(files, roles),
			descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil)))
		h.answer = func(s *svcSpec) (*HelperResult, error) {
			if s.req.Action == ActionWriteFiles {
				return &HelperResult{Error: HErrFilesDiffer, Differ: []string{"/srv/wa10-app/compose.yaml"}}, nil
			}
			return base(s)
		}
		res, _ := h.do(recreateOp("x2", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_FILES_DIFFER || !slices.Equal(r.GetFilesDiffer(), []string{"/srv/wa10-app/compose.yaml"}) {
			t.Fatalf("got %v", res)
		}
		if h.reqs[len(h.reqs)-1].req.Action == ActionComposeUp {
			t.Fatal("Compose ran after files_differ")
		}
	})
	t.Run("system path", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		c := composePart(map[string]string{"/etc/wa10/compose.yaml": "x"}, map[string]string{"/etc/wa10/compose.yaml": "compose"})
		c.WorkingDir, c.ConfigFiles = "/proc/wa10", []string{"/etc/wa10/compose.yaml"}
		h.answer = dumpAnswer(bundleJSON(t, c, descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil)))
		res, _ := h.do(recreateOp("x3", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES))
		if res.GetRestoreStackRecreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_SYSTEM_PATH {
			t.Fatalf("got %v", res)
		}
	})
	t.Run("compose fails", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		base := dumpAnswer(bundleJSON(t, composePart(files, roles),
			descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil)))
		h.answer = func(s *svcSpec) (*HelperResult, error) {
			if s.req.Action == ActionComposeUp {
				return &HelperResult{Error: HErrCompose, ExitCode: 1}, nil
			}
			return base(s)
		}
		res, _ := h.do(recreateOp("x4", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_COMPOSE || r.GetComposeExitCode() != 1 {
			t.Fatalf("got %v", res)
		}
	})
}

func TestStartOrder(t *testing.T) {
	d := &Description{}
	add := func(name string, labels map[string]string, hc map[string]any) {
		var c DescContainer
		b := bundleJSON(t, nil, descContainer(name, "busybox:1.37", labels, hc, nil))
		bd, err := ParseBundle(b)
		if err != nil {
			t.Fatal(err)
		}
		c = bd.Docker.Containers[0]
		d.Containers = append(d.Containers, c)
	}
	add("a", projectLabels("p", "a", "b:service_started:false"), nil)
	add("b", projectLabels("p", "b", "a:service_started:false"), nil) // cycle a <-> b
	add("c", projectLabels("p", "c", ""), map[string]any{"NetworkMode": "container:a", "VolumesFrom": []string{"b:ro"}})
	deps := dependencies(d)
	order, cycle := startOrder(d, deps)
	if !cycle || !slices.Equal(order, []string{"a", "b", "c"}) {
		t.Fatalf("order %v cycle %v", order, cycle)
	}
	if len(deps["c"]) != 2 {
		t.Fatalf("deps of c: %v", deps["c"])
	}
}

func TestRecreateRemovesWhatItCreatedOnFailure(t *testing.T) {
	h := newHarness(t)
	h.f.present["busybox:1.37"] = true
	h.f.startErr["wa10-app-web-1"] = errors.New("port is already allocated")
	h.answer = dumpAnswer(bundleJSON(t, nil,
		descContainer("wa10-app-db-1", "busybox:1.37", projectLabels("wa10-app", "db", ""), nil, nil),
		descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", "db:service_started:false"), nil, nil)))
	res, _ := h.do(recreateOp("f1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
	if res.GetRestoreStackRecreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_START || strings.Contains(res.GetDetail(), "allocated") {
		t.Fatalf("got %v", res)
	}
	if !slices.Equal(h.f.removed, []string{dockerfake.ID("wa10-app-db-1"), dockerfake.ID("wa10-app-web-1")}) {
		t.Fatalf("removed %v", h.f.removed)
	}
}

func TestRecover(t *testing.T) {
	h := newHarness(t)
	leftover := dockerfake.Container{ID: dockerfake.ID("wa10-svc"), Name: "ferryway-svc-rx-000000", Image: "sha256:" + strings.Repeat("cd", 32),
		Labels: map[string]string{inventory.LabelFerryway: "service", LabelOperation: "op-1", LabelRestore: "true"}}
	// A backup service container (stage 6): same operation label, its own sweep.
	backup := dockerfake.Container{ID: dockerfake.ID("wa10-bak"), Name: "ferryway-svc-bak", Image: "sha256:" + strings.Repeat("cd", 32),
		Labels: map[string]string{inventory.LabelFerryway: "service", LabelOperation: "op-2"}}
	h.f.AddContainer(backup.JSON())
	helperOfStage4 := dockerfake.Container{ID: dockerfake.ID("wa10-def"), Name: "ferryway-svc-def", Image: "sha256:" + strings.Repeat("cd", 32),
		Labels: map[string]string{inventory.LabelFerryway: "service"}}
	h.f.AddContainer(leftover.JSON())
	h.f.AddContainer(helperOfStage4.JSON())
	h.f.AddContainer(composeContainer("wa10-app", "web", "running").JSON())
	n, err := h.e.Recover(context.Background())
	if err != nil || n != 1 || !slices.Equal(h.f.removed, []string{leftover.ID}) {
		t.Fatalf("n %d err %v removed %v", n, err, h.f.removed)
	}
}

func TestCreateConfigSharedNamespace(t *testing.T) {
	bd, err := ParseBundle(bundleJSON(t, nil, descContainer("wa10-side", "busybox:1.37", nil,
		map[string]any{"NetworkMode": "container:wa10-web", "PortBindings": map[string]any{"80/tcp": []any{map[string]any{"HostPort": "8080"}}},
			"Dns": []string{"192.0.2.53"}, "ExtraHosts": []string{"a:192.0.2.1"}}, nil)))
	if err != nil {
		t.Fatal(err)
	}
	c := bd.Docker.Containers[0]
	c.Config.Hostname, c.Config.Domainname = "wa10-web", "example.test"
	cfg, hc := createConfig(&c)
	if cfg.Hostname != "" || cfg.Domainname != "" || hc.PortBindings != nil || hc.DNS != nil || hc.ExtraHosts != nil ||
		string(hc.NetworkMode) != "container:wa10-web" || cfg.Image != "busybox:1.37" {
		t.Fatalf("cfg %+v hc %+v", cfg, hc)
	}
	if c.Config.Hostname != "wa10-web" {
		t.Fatal("the description itself must not change")
	}
	// Another network mode keeps everything; an empty reference falls back to the image ID.
	c2 := bd.Docker.Containers[0]
	cfgCopy, hcCopy := *c2.Config, *c2.HostConfig
	cfgCopy.Hostname, cfgCopy.Image, hcCopy.NetworkMode = "wa10-host", "", "bridge"
	c2.Config, c2.HostConfig = &cfgCopy, &hcCopy
	cfg, hc = createConfig(&c2)
	if cfg.Hostname != "wa10-host" || hc.DNS == nil || cfg.Image != c2.Image {
		t.Fatalf("cfg %+v", cfg)
	}
}

// A run-once service (depends_on service_completed_successfully) is done when it exits
// with code 0; another exit code fails at once and leaves the started containers.
func TestRecreateRunOnceService(t *testing.T) {
	bundle := func(t *testing.T) []byte {
		return bundleJSON(t, nil,
			descContainer("wa10-app-migrate-1", "busybox:1.37", projectLabels("wa10-app", "migrate", ""), nil, nil),
			descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", "migrate:service_completed_successfully:false"), nil, nil))
	}
	h := newHarness(t)
	h.f.present["busybox:1.37"] = true
	h.f.startedExit["wa10-app-migrate-1"] = 0
	h.answer = dumpAnswer(bundle(t))
	res, _ := h.do(recreateOp("o1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
	r := res.GetRestoreStackRecreate()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(r.GetContainers()) != 2 {
		t.Fatalf("got %v", res)
	}
	if m := r.GetContainers()[0]; m.GetName() != "wa10-app-migrate-1" || !m.GetUp() || m.GetStatus() != "exited" || m.GetExitCode() != 0 {
		t.Fatalf("migrate: %v", m)
	}
	if !slices.Equal(h.f.started, []string{"wa10-app-migrate-1", "wa10-app-web-1"}) {
		t.Fatalf("started %v", h.f.started)
	}

	h = newHarness(t)
	h.f.present["busybox:1.37"] = true
	h.f.startedExit["wa10-app-migrate-1"] = 3
	h.answer = dumpAnswer(bundle(t))
	op := recreateOp("o2", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION)
	op.GetRestoreStackRecreate().HealthTimeoutS = 60
	start := time.Now()
	res, _ = h.do(op)
	r = res.GetRestoreStackRecreate()
	if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY || time.Since(start) > 10*time.Second {
		t.Fatalf("got %v after %v", res, time.Since(start))
	}
	if len(h.f.removed) != 0 || len(r.GetContainers()) != 1 || r.GetContainers()[0].GetExitCode() != 3 || r.GetContainers()[0].GetUp() {
		t.Fatalf("removed %v states %v", h.f.removed, r.GetContainers())
	}
}

// The dependency wait honours health_timeout_s, and a dependency that never gets
// healthy leaves the started containers in place (resolved point 13).
func TestRecreateDependencyTimeout(t *testing.T) {
	h := newHarness(t)
	h.f.present["busybox:1.37"] = true
	h.f.startedHealth["wa10-app-db-1"] = "starting"
	h.answer = dumpAnswer(bundleJSON(t, nil,
		descContainer("wa10-app-db-1", "busybox:1.37", projectLabels("wa10-app", "db", ""), nil, nil),
		descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", "db:service_healthy:false"), nil, nil)))
	start := time.Now()
	res, _ := h.do(recreateOp("d1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION)) // health 1 s
	r := res.GetRestoreStackRecreate()
	if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY || res.GetDetail() != "not_healthy: wa10-app-db-1" ||
		time.Since(start) > 10*time.Second {
		t.Fatalf("got %v after %v", res, time.Since(start))
	}
	if len(h.f.removed) != 0 || !slices.Equal(h.f.started, []string{"wa10-app-db-1"}) || len(r.GetContainers()) != 1 ||
		r.GetContainers()[0].GetHealth() != "starting" {
		t.Fatalf("removed %v started %v states %v", h.f.removed, h.f.started, r.GetContainers())
	}
}

// A container whose restart policy starts it again (unless-stopped, always) is not a
// run-once one: exited with code 0, it is not up.
func TestRecreateExitedServiceNotUp(t *testing.T) {
	h := newHarness(t)
	h.f.present["busybox:1.37"] = true
	h.f.startedExit["wa10-app-web-1"] = 0
	h.answer = dumpAnswer(bundleJSON(t, nil,
		descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""),
			map[string]any{"NetworkMode": "bridge", "RestartPolicy": map[string]any{"Name": "unless-stopped"}}, nil)))
	res, _ := h.do(recreateOp("x1", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
	r := res.GetRestoreStackRecreate()
	if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY || len(r.GetContainers()) != 1 || r.GetContainers()[0].GetUp() {
		t.Fatalf("got %v", res)
	}
}
