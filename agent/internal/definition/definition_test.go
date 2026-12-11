package definition

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/svc"
)

const plantedEnv = "fw-planted-env-5521"

func sh(svc, label, current, version string) *agentv1.ServiceHash {
	return &agentv1.ServiceHash{Service: svc, LabelHash: label, CurrentHash: current, DeployedComposeVersion: version}
}

func TestDriftTable(t *testing.T) {
	D := agentv1.DefinitionDrift_DEFINITION_DRIFT_NONE
	cases := []struct {
		name string
		in   DriftInput
		want agentv1.DefinitionDrift
		warn bool
	}{
		{"single or portainer", DriftInput{NotApplicable: true, ConfigMissing: true}, agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE, false},
		{"moved wins over helper failure", DriftInput{ConfigMissing: true, HelperFailed: true}, agentv1.DefinitionDrift_DEFINITION_DRIFT_MOVED, false},
		{"helper failed", DriftInput{HelperFailed: true, Services: []*agentv1.ServiceHash{sh("a", "h", "h", "5.8.0")}}, agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, false},
		{"no current hash", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "", "5.8.0")}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, false},
		{"portainer-like empty version", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "h", "")}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, false},
		{"mismatch across majors (K8)", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "x", "2.35.0"), sh("b", "h", "x", "5.8.0")}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, true},
		{"equal across majors", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "h", "2.35.0")}, ComposeVersion: "5.8.0"}, D, false},
		{"newer same version", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "x", "5.8.0"), sh("b", "h", "h", "5.8.0")}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, false},
		{"newer same major", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "x", "5.7.1")}, ComposeVersion: "v5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, true},
		{"none", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "h", "5.0.1")}, ComposeVersion: "5.8.0"}, D, false},
		{"no services", DriftInput{ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, false},
		{"service in files, no container", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "h", "5.8.0"),
			{Service: "b", CurrentHash: "x", NotDeployed: true}}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, false},
		{"not deployed beside an old major", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "h", "2.35.0"),
			{Service: "b", CurrentHash: "x", NotDeployed: true}}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, false},
		{"only the differing service counts for row 4", DriftInput{Services: []*agentv1.ServiceHash{sh("a", "h", "h", "2.35.0"),
			sh("b", "h", "x", "5.8.0")}, ComposeVersion: "5.8.0"}, agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, false},
	}
	for _, c := range cases {
		got, warns := Drift(c.in)
		if got != c.want || (len(warns) > 0) != c.warn {
			t.Errorf("%s: got %v %v", c.name, got, warns)
		}
		if c.warn && warns[0] != WarnComposeVersionDiffers {
			t.Errorf("%s: warning %v", c.name, warns)
		}
	}
}

// stackEngine builds a Compose project "fw-app" (web uses db's network
// namespace and volumes-from), a standalone container and the agent.
func stackEngine(seed string) (*dockerfake.Engine, map[string]string) {
	e := dockerfake.New()
	ids := map[string]string{"web": dockerfake.ID("web" + seed), "db": dockerfake.ID("db" + seed), "single": dockerfake.ID("single" + seed),
		"agent": dockerfake.ID("agent")}
	labels := func(svc string, extra map[string]string) map[string]string {
		m := map[string]string{
			inventory.LabelProject: "fw-app", inventory.LabelService: svc, inventory.LabelWorkingDir: "/srv/fw-app",
			inventory.LabelConfigFiles: "/srv/fw-app/compose.yaml", inventory.LabelConfigHash: "hash-" + svc,
			inventory.LabelVersion: "5.8.0", inventory.LabelOneoff: "False", inventory.LabelContainerNumber: "1",
		}
		for k, v := range extra {
			m[k] = v
		}
		return m
	}
	e.AddContainer(dockerfake.Container{ID: ids["agent"], Name: "ferryway-agent", Image: "sha256:" + dockerfake.ID("agentimg"),
		Labels: map[string]string{inventory.LabelFerryway: "agent"}}.JSON())
	e.AddContainer(dockerfake.Container{ID: ids["db"], Name: "fw-app-db-1", Image: "sha256:" + dockerfake.ID("pg"), ImageRef: "postgres:18",
		Labels: labels("db", nil), Env: []string{"POSTGRES_PASSWORD=" + plantedEnv},
		Mounts:   []dockerfake.Mount{{Type: "volume", Name: "fw-app_pgdata", Destination: "/var/lib/postgresql/data", RW: true}, {Type: "volume", Name: strings.Repeat("cd", 32), Destination: "/tmpdata", RW: true}},
		Networks: map[string][]string{"fw-app_default": {"fw-app-db-1", "db", ids["db"][:12]}}, Restart: "unless-stopped"}.JSON())
	e.AddContainer(dockerfake.Container{ID: ids["web"], Name: "fw-app-web-1", Image: "sha256:" + dockerfake.ID("webimage"), ImageRef: "fw-web:1",
		Labels:      labels("web", map[string]string{inventory.LabelDependsOn: "init:service_completed_successfully:false,db:service_healthy:true"}),
		NetworkMode: "container:" + ids["db"], PidMode: "container:" + ids["db"][:12], VolumesFrom: []string{ids["db"] + ":ro"},
		Created: "2026-12-03T10:00:00Z"}.JSON())
	e.AddContainer(dockerfake.Container{ID: ids["single"], Name: "fw-single", Image: "sha256:" + dockerfake.ID("bb"), ImageRef: "busybox:1.37",
		Binds: []string{"/srv/fw-single:/data"}, Mounts: []dockerfake.Mount{{Type: "bind", Source: "/srv/fw-single", Destination: "/data", RW: true}},
		Networks: map[string][]string{"bridge": nil}, Ports: map[string][][2]string{"80/tcp": {{"", "8080"}}}, Restart: "always"}.JSON())
	e.AddVolume(dockerfake.Volume("fw-app_pgdata", "local", map[string]string{"type": "cifs", "o": "password=" + plantedEnv}, map[string]string{inventory.LabelProject: "fw-app"}))
	e.AddVolume(dockerfake.Volume(strings.Repeat("cd", 32), "local", nil, nil))
	e.AddNetwork(dockerfake.Network("n1", "fw-app_default", "bridge", map[string]string{inventory.LabelProject: "fw-app"}, nil, []map[string]string{{"Subnet": "192.0.2.0/24"}}))
	e.AddNetwork(dockerfake.Network("n0", "bridge", "bridge", nil, nil, nil))
	return e, ids
}

type fakeRunner struct {
	calls   []svc.Spec
	missing map[string]bool // bind paths reported missing by the "engine"
	respond func(req HelperRequest) ([]byte, error)
}

func (f *fakeRunner) Run(_ context.Context, s svc.Spec) ([]byte, error) {
	f.calls = append(f.calls, s)
	for _, b := range s.Binds {
		if f.missing[b.Path] {
			return nil, &svc.MissingBindError{Path: b.Path}
		}
	}
	var req HelperRequest
	if err := json.Unmarshal(bytes.TrimSpace(s.Stdin), &req); err != nil {
		return nil, err
	}
	return f.respond(req)
}

func reader(e *dockerfake.Engine, r Runner) *Reader {
	return &Reader{Scanner: &inventory.Scanner{API: e, Hostname: func() (string, error) { return dockerfake.ID("agent")[:12], nil }},
		Runner: r, NamePrefix: "fw-test-svc-"}
}

func read(t *testing.T, rd *Reader, key string, files bool) (*agentv1.DefinitionResult, error) {
	t.Helper()
	scan, st, err := rd.Resolve(context.Background(), key)
	if err != nil {
		t.Fatal(err)
	}
	return rd.Read(context.Background(), "0193a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b", scan, st, files)
}

func okHelper(hashes map[string]string) func(HelperRequest) ([]byte, error) {
	return func(req HelperRequest) ([]byte, error) {
		return json.Marshal(HelperResponse{
			Files: []HelperFile{
				{Path: "/srv/fw-app/compose.yaml", Role: agentv1.FileRole_FILE_ROLE_COMPOSE, Content: []byte("services: {}\n")},
				{Path: "/srv/fw-app/.env", Role: agentv1.FileRole_FILE_ROLE_DOTENV, Content: []byte("PW=" + plantedEnv + "\n")},
			},
			Missing: []string{}, ComposeVersion: "5.8.0", Hashes: hashes,
			EnvFilesOutside: []string{"/opt/fw-shared/app.env"}, BuildOnly: []string{"web"},
		})
	}
}

func TestReadSingleContainer(t *testing.T) {
	e, _ := stackEngine("")
	fr := &fakeRunner{}
	res, err := read(t, reader(e, fr), "container:fw-single", true)
	if err != nil {
		t.Fatal(err)
	}
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE || len(fr.calls) != 0 || len(res.GetFiles()) != 0 || res.GetWorkingDir() != "" {
		t.Fatalf("single container: drift %v calls %d", res.GetDrift(), len(fr.calls))
	}
	var d struct {
		Containers []map[string]any
		Networks   []map[string]any
		Volumes    []map[string]any
	}
	if err := json.Unmarshal(res.GetDockerDescription(), &d); err != nil {
		t.Fatal(err)
	}
	if len(d.Containers) != 1 || len(d.Networks) != 1 || len(d.Volumes) != 0 {
		t.Fatalf("description %s", res.GetDockerDescription())
	}
	hc := d.Containers[0]["HostConfig"].(map[string]any)
	if hc["RestartPolicy"].(map[string]any)["Name"] != "always" || hc["Binds"].([]any)[0] != "/srv/fw-single:/data" || hc["PortBindings"] == nil {
		t.Fatalf("host config %v", hc)
	}
}

func TestReadComposeNone(t *testing.T) {
	e, ids := stackEngine("")
	fr := &fakeRunner{respond: okHelper(map[string]string{"web": "hash-web", "db": "hash-db"})}
	res, err := read(t, reader(e, fr), "compose:fw-app", true)
	if err != nil {
		t.Fatal(err)
	}
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NONE {
		t.Fatalf("drift %v warnings %v", res.GetDrift(), res.GetWarnings())
	}
	if res.GetWorkingDir() != "/srv/fw-app" || res.GetConfigFiles()[0] != "/srv/fw-app/compose.yaml" || res.GetWorkingDirMixed() {
		t.Fatalf("labels %v", res)
	}
	if len(res.GetFiles()) != 2 || res.GetFiles()[0].GetSha256() == "" || res.GetComposeVersion() != "5.8.0" {
		t.Fatalf("files %v", res.GetFiles())
	}
	if len(res.GetServiceHashes()) != 2 || res.GetServiceHashes()[0].GetService() != "db" || res.GetServiceHashes()[1].GetCurrentHash() != "hash-web" {
		t.Fatalf("hashes %v", res.GetServiceHashes())
	}
	want := []string{WarnAnonymousVolume + ":" + strings.Repeat("cd", 32), WarnEnvFileOutside + ":/opt/fw-shared/app.env", WarnBuiltLocally + ":web"}
	if strings.Join(res.GetWarnings(), "|") != strings.Join(want, "|") {
		t.Fatalf("warnings %v", res.GetWarnings())
	}
	// Service container: own image, same-path read-only bind, DAC_READ_SEARCH only, test name prefix.
	if len(fr.calls) != 1 {
		t.Fatalf("runs %d", len(fr.calls))
	}
	s := fr.calls[0]
	if s.Image != "sha256:"+dockerfake.ID("agentimg") || len(s.Binds) != 1 || s.Binds[0] != (svc.Bind{Path: "/srv/fw-app", ReadOnly: true}) ||
		len(s.CapAdd) != 1 || s.CapAdd[0] != "DAC_READ_SEARCH" || !strings.HasPrefix(s.Name, "fw-test-svc-0193a1b2-") || s.Cmd[1] != HelperCommand {
		t.Fatalf("spec %+v", s)
	}
	// The description carries env and volume options (it is a definition), with IDs replaced by names.
	desc := string(res.GetDockerDescription())
	if !strings.Contains(desc, plantedEnv) {
		t.Fatal("description must be complete")
	}
	for _, id := range []string{ids["db"], ids["web"], ids["db"][:12]} {
		if strings.Contains(desc, id) {
			t.Fatalf("container id %s left in the description", id)
		}
	}
	for _, s := range []string{`"NetworkMode":"container:fw-app-db-1"`, `"PidMode":"container:fw-app-db-1"`, `"VolumesFrom":["fw-app-db-1:ro"]`,
		`"com.docker.compose.depends_on":"db:service_healthy:true,init:service_completed_successfully:false"`} {
		if !strings.Contains(desc, s) {
			t.Fatalf("description lacks %s", s)
		}
	}
}

func TestReadComposeNewerMovedUnknown(t *testing.T) {
	e, _ := stackEngine("")
	fr := &fakeRunner{respond: okHelper(map[string]string{"web": "hash-web-changed", "db": "hash-db"})}
	res, err := read(t, reader(e, fr), "compose:fw-app", true)
	if err != nil || res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER {
		t.Fatalf("newer: %v %v", err, res.GetDrift())
	}

	// Working dir missing on the host: the engine refuses the bind, the agent drops
	// it and, with nothing left to mount, reports every file missing: MOVED.
	fr = &fakeRunner{missing: map[string]bool{"/srv/fw-app": true}, respond: okHelper(nil)}
	res, err = read(t, reader(e, fr), "compose:fw-app", true)
	if err != nil {
		t.Fatal(err)
	}
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_MOVED || len(fr.calls) != 1 || res.GetMissingFiles()[0] != "/srv/fw-app/compose.yaml" {
		t.Fatalf("moved: %v calls %d missing %v", res.GetDrift(), len(fr.calls), res.GetMissingFiles())
	}

	// Helper failure: UNKNOWN, and Compose output never appears.
	fr = &fakeRunner{respond: func(HelperRequest) ([]byte, error) { return nil, errors.New("exited with status 1") }}
	res, err = read(t, reader(e, fr), "compose:fw-app", true)
	if err != nil || res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN || !contains(res.GetWarnings(), WarnHelperFailed) {
		t.Fatalf("helper failed: %v %v %v", err, res.GetDrift(), res.GetWarnings())
	}

	// Compose error reported by the helper as a code.
	fr = &fakeRunner{respond: func(HelperRequest) ([]byte, error) {
		return json.Marshal(HelperResponse{Error: HelperErrComposeHash, ComposeVersion: "5.8.0"})
	}}
	res, _ = read(t, reader(e, fr), "compose:fw-app", true)
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN || !contains(res.GetWarnings(), HelperErrComposeHash) {
		t.Fatalf("compose error: %v %v", res.GetDrift(), res.GetWarnings())
	}

	// Portainer-matched: no files read.
	fr = &fakeRunner{}
	res, _ = read(t, reader(e, fr), "compose:fw-app", false)
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE || len(fr.calls) != 0 || res.GetWorkingDir() != "/srv/fw-app" {
		t.Fatalf("read_compose_files=false: %v", res.GetDrift())
	}

	// No runner (own image unknown): UNKNOWN with a warning.
	rd := reader(e, nil)
	res, _ = read(t, rd, "compose:fw-app", true)
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN || !contains(res.GetWarnings(), WarnHelperUnavailable) {
		t.Fatalf("no helper: %v %v", res.GetDrift(), res.GetWarnings())
	}
}

func TestReadServiceNotDeployed(t *testing.T) {
	e, _ := stackEngine("")
	// "worker" is in the files with no container; "batch" has scale 0: only worker counts.
	fr := &fakeRunner{respond: func(req HelperRequest) ([]byte, error) {
		b, err := okHelper(map[string]string{"web": "hash-web", "db": "hash-db", "worker": "hash-w", "batch": "hash-b"})(req)
		if err != nil {
			return nil, err
		}
		var hr HelperResponse
		_ = json.Unmarshal(b, &hr)
		hr.MayNotRun = []string{"batch"}
		return json.Marshal(hr)
	}}
	res, err := read(t, reader(e, fr), "compose:fw-app", true)
	if err != nil {
		t.Fatal(err)
	}
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER || !contains(res.GetWarnings(), WarnServiceNotDeployed+":worker") ||
		contains(res.GetWarnings(), WarnServiceNotDeployed+":batch") {
		t.Fatalf("drift %v warnings %v", res.GetDrift(), res.GetWarnings())
	}
	last := res.GetServiceHashes()[len(res.GetServiceHashes())-1]
	if len(res.GetServiceHashes()) != 3 || last.GetService() != "worker" || !last.GetNotDeployed() || last.GetLabelHash() != "" {
		t.Fatalf("hashes %v", res.GetServiceHashes())
	}
}

func TestReadSeveralEnvFiles(t *testing.T) {
	e2 := dockerfake.New()
	e2.AddContainer(dockerfake.Container{ID: dockerfake.ID("agent"), Name: "ferryway-agent", Image: "sha256:" + dockerfake.ID("agentimg"),
		Labels: map[string]string{inventory.LabelFerryway: "agent"}}.JSON())
	e2.AddContainer(dockerfake.Container{ID: dockerfake.ID("env"), Name: "fw-env-app-1", Image: "sha256:" + dockerfake.ID("x"),
		Labels: map[string]string{inventory.LabelProject: "fw-env", inventory.LabelService: "app", inventory.LabelWorkingDir: "/srv/fw-env",
			inventory.LabelConfigFiles: "/srv/fw-env/compose.yaml", inventory.LabelEnvironmentFile: "/srv/fw-env/a.env,/opt/fw-defs/b.env",
			inventory.LabelConfigHash: "h", inventory.LabelVersion: "5.8.0"}}.JSON())
	var got HelperRequest
	fr := &fakeRunner{respond: func(req HelperRequest) ([]byte, error) {
		got = req
		return okHelper(map[string]string{"app": "h"})(req)
	}}
	res, err := read(t, reader(e2, fr), "compose:fw-env", true)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(got.EnvironmentFiles, ",") != "/srv/fw-env/a.env,/opt/fw-defs/b.env" || len(fr.calls) != 1 ||
		len(fr.calls[0].Binds) != 2 || strings.Join(res.GetEnvironmentFiles(), ",") != "/srv/fw-env/a.env,/opt/fw-defs/b.env" {
		t.Fatalf("request %+v binds %v result %v", got, fr.calls, res.GetEnvironmentFiles())
	}
}

func TestReadRefusesCustomDockerRoot(t *testing.T) {
	e := dockerfake.New()
	e.SysInfo.DockerRootDir = "/srv/fw-docker"
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("agent"), Name: "ferryway-agent", Image: "sha256:" + dockerfake.ID("agentimg"),
		Labels: map[string]string{inventory.LabelFerryway: "agent"}}.JSON())
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("odd"), Name: "fw-odd-app-1", Image: "sha256:" + dockerfake.ID("x"),
		Labels: map[string]string{inventory.LabelProject: "fw-odd", inventory.LabelService: "app", inventory.LabelWorkingDir: "/srv/fw-docker/volumes/v/_data",
			inventory.LabelConfigFiles: "/srv/fw-docker/volumes/v/_data/compose.yaml", inventory.LabelConfigHash: "h", inventory.LabelVersion: "5.8.0"}}.JSON())
	fr := &fakeRunner{}
	res, err := read(t, reader(e, fr), "compose:fw-odd", true)
	if err != nil {
		t.Fatal(err)
	}
	if len(fr.calls) != 0 || !contains(res.GetWarnings(), WarnSystemPath) {
		t.Fatalf("calls %d warnings %v", len(fr.calls), res.GetWarnings())
	}
}

func TestReadRefusesSystemPathMounts(t *testing.T) {
	e := dockerfake.New()
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("agent"), Name: "ferryway-agent", Image: "sha256:" + dockerfake.ID("agentimg"),
		Labels: map[string]string{inventory.LabelFerryway: "agent"}}.JSON())
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("odd"), Name: "fw-odd-app-1", Image: "sha256:" + dockerfake.ID("x"),
		Labels: map[string]string{inventory.LabelProject: "fw-odd", inventory.LabelService: "app", inventory.LabelWorkingDir: "/",
			inventory.LabelConfigFiles: "/compose.yaml", inventory.LabelConfigHash: "h", inventory.LabelVersion: "5.8.0"}}.JSON())
	fr := &fakeRunner{}
	res, err := read(t, reader(e, fr), "compose:fw-odd", true)
	if err != nil {
		t.Fatal(err)
	}
	if len(fr.calls) != 0 || res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN || !contains(res.GetWarnings(), WarnSystemPath) {
		t.Fatalf("calls %d drift %v warnings %v", len(fr.calls), res.GetDrift(), res.GetWarnings())
	}
}

func TestReadTooLarge(t *testing.T) {
	e, _ := stackEngine("")
	fr := &fakeRunner{respond: func(HelperRequest) ([]byte, error) {
		return json.Marshal(HelperResponse{TooLarge: "/srv/fw-app/compose.yaml"})
	}}
	_, err := read(t, reader(e, fr), "compose:fw-app", true)
	var tl *TooLargeError
	if !errors.As(err, &tl) || err.Error() != "definition_too_large: /srv/fw-app/compose.yaml" {
		t.Fatalf("err %v", err)
	}
	// The agent re-checks the sizes the helper sent.
	fr = &fakeRunner{respond: func(HelperRequest) ([]byte, error) {
		big := bytes.Repeat([]byte("x"), MaxFileBytes+1)
		return json.Marshal(HelperResponse{Files: []HelperFile{{Path: "/srv/fw-app/compose.yaml", Content: big}}})
	}}
	if _, err := read(t, reader(e, fr), "compose:fw-app", true); !errors.As(err, &tl) {
		t.Fatalf("err %v", err)
	}
}

func TestResolveUnknownAndExcluded(t *testing.T) {
	e, _ := stackEngine("")
	rd := reader(e, nil)
	for _, key := range []string{"compose:fw-other", "container:ferryway-agent", "container:fw-app-db-1"} {
		if _, _, err := rd.Resolve(context.Background(), key); !errors.Is(err, ErrUnknownStack) {
			t.Fatalf("%s: %v", key, err)
		}
	}
}

func TestDescriptionLeavesOutOneOffContainers(t *testing.T) {
	e, _ := stackEngine("")
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("run"), Name: "fw-app-web-run-0a1b2c", Image: "sha256:" + dockerfake.ID("webimage"),
		Labels: map[string]string{
			inventory.LabelProject: "fw-app", inventory.LabelService: "web", inventory.LabelWorkingDir: "/srv/fw-app",
			inventory.LabelConfigFiles: "/srv/fw-app/compose.yaml", inventory.LabelConfigHash: "hash-web",
			inventory.LabelVersion: "5.8.0", inventory.LabelOneoff: "True",
		}}.JSON())
	fr := &fakeRunner{respond: okHelper(map[string]string{"web": "hash-web", "db": "hash-db"})}
	res, err := read(t, reader(e, fr), "compose:fw-app", true)
	if err != nil {
		t.Fatal(err)
	}
	desc := string(res.GetDockerDescription())
	if strings.Contains(desc, "fw-app-web-run-0a1b2c") || !strings.Contains(desc, "fw-app-web-1") {
		t.Fatalf("description %s", desc)
	}
	// A stack of one-off containers only is still described.
	only := &inventory.Stack{Containers: []*inventory.Container{{Compose: &agentv1.ComposeLabels{Oneoff: true}}}}
	if len(describedContainers(only)) != 1 {
		t.Fatal("one-off only stack")
	}
}

func TestHelperMountsAndMixedLabels(t *testing.T) {
	got := HelperMounts(&HelperRequest{WorkingDir: "/srv/fw-app", ConfigFiles: []string{"/srv/fw-app/compose.yaml", "/srv/fw-app/sub/x.yaml", "/opt/fw-defs/compose.yaml"},
		EnvironmentFiles: []string{"/opt/fw-defs/env/prod.env", "/srv/fw-app/b.env"}})
	if strings.Join(got, ",") != "/opt/fw-defs,/srv/fw-app" {
		t.Fatalf("mounts %v", got)
	}
	st := &inventory.Stack{Containers: []*inventory.Container{
		{Compose: &agentv1.ComposeLabels{WorkingDir: "/srv/old", Service: "a"}},
		{Compose: &agentv1.ComposeLabels{WorkingDir: "/srv/new", Service: "b"}},
		{Compose: &agentv1.ComposeLabels{WorkingDir: "/srv/other", Oneoff: true}},
	}}
	if !workingDirMixed(st) {
		t.Fatal("mixed working dirs (K2)")
	}
	st.Containers = st.Containers[1:]
	if workingDirMixed(st) {
		t.Fatal("one-off containers do not count")
	}
}

func contains(s []string, v string) bool {
	for _, x := range s {
		if x == v {
			return true
		}
	}
	return false
}
