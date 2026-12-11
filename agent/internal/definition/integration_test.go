//go:build integration

// Integration test against a real Docker Engine, run by `./dev go-it`: a
// throwaway Docker-in-Docker engine gets the agent image and the compiled test
// binaries, and each binary runs inside a container of the agent image (which
// ships the Compose binary), with that engine's socket and a work directory
// mounted at the same path:
//
//	go test -c -tags integration -o <out>/definition.test ./internal/definition
//	docker run --rm --name fw-it-runner -v /var/run/docker.sock:/var/run/docker.sock \
//	  -v <out>:<out>:ro -v <work>:<work> --tmpfs /tmp -e FW_IT_WORK=<work> \
//	  --entrypoint <out>/definition.test <agent image> -test.v
//
// Every Docker object it creates is named fw-it-* and removed at the end. The
// runner container itself carries the agent image's io.ferryway.component label,
// so it is excluded from the inventory and used as the helper image.
package definition

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/svc"
)

const itProject = "fw-it-defs"

func itCompose(t *testing.T, dir string, args ...string) {
	t.Helper()
	cmd := exec.Command(ComposeBinary, append([]string{"-p", itProject, "--project-directory", dir, "-f", dir + "/compose.yaml"}, args...)...)
	cmd.Env = []string{"PATH=/usr/local/bin", "HOME=/tmp"}
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("compose %v: %v\n%s", args, err, out)
	}
}

func TestIntegrationDefinitionRead(t *testing.T) {
	work := os.Getenv("FW_IT_WORK")
	if work == "" {
		t.Skip("FW_IT_WORK not set")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer dc.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()

	dir := filepath.Join(work, itProject)
	moved := dir + "-moved"
	_ = os.RemoveAll(dir)
	_ = os.RemoveAll(moved)
	if err := os.MkdirAll(filepath.Join(dir, "data"), 0o700); err != nil {
		t.Fatal(err)
	}
	files := map[string]string{
		"compose.yaml": `services:
  app:
    image: busybox:1.37
    command: ["sleep", "3600"]
    env_file: app.env
    environment:
      GREETING: ${GREETING}
    depends_on:
      db: {condition: service_started}
  db:
    image: busybox:1.37
    command: ["sleep", "3600"]
    volumes:
      - ./data:/data
      - fw-it-vol:/vol
volumes:
  fw-it-vol: {}
`,
		".env":    "GREETING=fw-it-hello\n",
		"app.env": "APP_SETTING=fw-it-value\n",
	}
	for n, c := range files {
		if err := os.WriteFile(filepath.Join(dir, n), []byte(c), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		for _, d := range []string{dir, moved} {
			if _, err := os.Stat(filepath.Join(d, "compose.yaml")); err == nil {
				cmd := exec.Command(ComposeBinary, "-p", itProject, "--project-directory", d, "-f", d+"/compose.yaml", "down", "-v", "-t", "1")
				cmd.Env = []string{"PATH=/usr/local/bin", "HOME=/tmp"}
				_ = cmd.Run()
			}
		}
		_ = os.RemoveAll(dir)
		_ = os.RemoveAll(moved)
	})
	itCompose(t, dir, "up", "-d")
	// Files owned by another uid, .env and app.env 0600, directory 0700 (K12, K13).
	for _, p := range []string{dir, filepath.Join(dir, ".env"), filepath.Join(dir, "app.env"), filepath.Join(dir, "compose.yaml")} {
		if err := os.Chown(p, 1234, 1234); err != nil {
			t.Fatal(err)
		}
	}

	scanner := &inventory.Scanner{API: dc, Hostname: os.Hostname}
	rd := &Reader{Scanner: scanner, Runner: &svc.Runner{API: dc}, NamePrefix: "fw-it-svc-"}
	readKey := func() *agentv1.DefinitionResult {
		t.Helper()
		scan, st, err := rd.Resolve(ctx, "compose:"+itProject)
		if err != nil {
			t.Fatal(err)
		}
		if scan.Own == nil {
			t.Fatal("runner container not found as own container")
		}
		res, err := rd.Read(ctx, "0193a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b", scan, st, true)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}

	// Inventory: the project is grouped, the runner excluded, the user bind not a system path.
	inv, err := (&inventory.Collector{Scanner: scanner}).Collect(ctx)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("inventory: api %s, store %s, %d stacks, %d excluded, warnings %v", inv.Host.GetApiVersion(), inv.Host.GetImageStore(),
		len(inv.Stacks), inv.Excluded, inv.Warnings)
	var found *agentv1.InvStack
	for _, s := range inv.Stacks {
		if s.GetKey() == "compose:"+itProject {
			found = s
		}
		if strings.Contains(s.GetKey(), "fw-it-runner") {
			t.Fatal("runner container not excluded")
		}
	}
	if found == nil || len(found.GetContainers()) != 2 {
		t.Fatalf("project not grouped: %v", found)
	}

	res := readKey()
	// Recreating every container with the same configuration keeps the description bytes.
	itCompose(t, dir, "up", "-d", "--force-recreate")
	if again := readKey(); !bytes.Equal(res.GetDockerDescription(), again.GetDockerDescription()) {
		_ = os.WriteFile(filepath.Join(work, "desc-before.json"), res.GetDockerDescription(), 0o644)
		_ = os.WriteFile(filepath.Join(work, "desc-after.json"), again.GetDockerDescription(), 0o644)
		t.Fatalf("description changed after force-recreate:\n%s\n%s", res.GetDockerDescription(), again.GetDockerDescription())
	}
	t.Logf("first read: drift %v, compose %s, files %d, warnings %v", res.GetDrift(), res.GetComposeVersion(), len(res.GetFiles()), res.GetWarnings())
	for _, s := range res.GetServiceHashes() {
		t.Logf("  service %s label %s current %s deployed %s", s.GetService(), s.GetLabelHash(), s.GetCurrentHash(), s.GetDeployedComposeVersion())
	}
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NONE || len(res.GetFiles()) != 3 {
		t.Fatalf("expected NONE with compose.yaml, .env and app.env: %v", res)
	}

	// .env change: only app's hash changes (K2) -> NEWER.
	if err := os.WriteFile(filepath.Join(dir, ".env"), []byte("GREETING=fw-it-changed\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	res = readKey()
	t.Logf("after .env change: drift %v", res.GetDrift())
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER {
		t.Fatalf("expected NEWER: %v", res.GetServiceHashes())
	}

	// Directory moved: MOVED, and the missing path is not created on the host.
	if err := os.Rename(dir, moved); err != nil {
		t.Fatal(err)
	}
	res = readKey()
	t.Logf("after move: drift %v, missing %v", res.GetDrift(), res.GetMissingFiles())
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_MOVED {
		t.Fatalf("expected MOVED")
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatal("missing working dir was created on the host")
	}

	// No service container left behind.
	list, err := dc.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range list.Items {
		for _, n := range c.Names {
			if strings.Contains(n, "fw-it-svc-") {
				t.Fatalf("service container %s left", n)
			}
		}
	}
}

// TestIntegrationEnvFilesAndUndeployed: a project started with two --env-file
// flags (one label joined with ",") reads both files and hashes equal to the
// labels; a profile-gated and a scale-0 service do not count; a service added to
// the files without `up` gives NEWER.
func TestIntegrationEnvFilesAndUndeployed(t *testing.T) {
	work := os.Getenv("FW_IT_WORK")
	if work == "" {
		t.Skip("FW_IT_WORK not set")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer dc.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	const project = "fw-it-envs"
	dir := filepath.Join(work, project)
	_ = os.RemoveAll(dir)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	base := `services:
  app:
    image: busybox:1.37
    command: ["sleep", "3600"]
    environment:
      FIRST: ${FIRST}
      SECOND: ${SECOND}
  debug:
    image: busybox:1.37
    command: ["sleep", "3600"]
    profiles: ["debug"]
  batch:
    image: busybox:1.37
    command: ["sleep", "3600"]
    scale: 0
`
	write := func(name, content string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write("compose.yaml", base)
	write("a.env", "FIRST=fw-it-a\nSECOND=fw-it-a\n")
	write("b.env", "SECOND=fw-it-b\n")
	args := []string{"-p", project, "--project-directory", dir, "-f", dir + "/compose.yaml",
		"--env-file", dir + "/a.env", "--env-file", dir + "/b.env"}
	compose := func(extra ...string) {
		t.Helper()
		cmd := exec.Command(ComposeBinary, append(slices.Clone(args), extra...)...)
		cmd.Env = []string{"PATH=/usr/local/bin", "HOME=/tmp"}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("compose %v: %v\n%s", extra, err, out)
		}
	}
	t.Cleanup(func() {
		cmd := exec.Command(ComposeBinary, append(slices.Clone(args), "down", "-v", "-t", "1")...)
		cmd.Env = []string{"PATH=/usr/local/bin", "HOME=/tmp"}
		_ = cmd.Run()
		_ = os.RemoveAll(dir)
	})
	compose("up", "-d")

	rd := &Reader{Scanner: &inventory.Scanner{API: dc, Hostname: os.Hostname}, Runner: &svc.Runner{API: dc}, NamePrefix: "fw-it-svc-"}
	read := func() *agentv1.DefinitionResult {
		t.Helper()
		scan, st, err := rd.Resolve(ctx, "compose:"+project)
		if err != nil {
			t.Fatal(err)
		}
		res, err := rd.Read(ctx, "0193a1b2-0000-7000-8000-000000000002", scan, st, true)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}
	res := read()
	t.Logf("two --env-file: label %q, drift %v, warnings %v", res.GetEnvironmentFile(), res.GetDrift(), res.GetWarnings())
	if res.GetEnvironmentFile() != dir+"/a.env,"+dir+"/b.env" ||
		strings.Join(res.GetEnvironmentFiles(), ",") != dir+"/a.env,"+dir+"/b.env" {
		t.Fatalf("environment_file label %q", res.GetEnvironmentFile())
	}
	labelFiles := 0
	for _, f := range res.GetFiles() {
		if f.GetRole() == agentv1.FileRole_FILE_ROLE_ENV_FILE_LABEL {
			labelFiles++
		}
	}
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NONE || labelFiles != 2 || len(res.GetMissingFiles()) != 0 {
		t.Fatalf("expected NONE with both env files: %v", res)
	}

	write("compose.yaml", base+`  added:
    image: busybox:1.37
    command: ["sleep", "3600"]
`)
	res = read()
	t.Logf("service added, not started: drift %v, warnings %v", res.GetDrift(), res.GetWarnings())
	if res.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER || !slices.Contains(res.GetWarnings(), WarnServiceNotDeployed+":added") {
		t.Fatalf("expected NEWER for a service not deployed: %v", res.GetWarnings())
	}
}

// TestIntegrationStandaloneContainer: a `docker run`-style container is its own
// unit, read from Docker only, and its description survives remove + recreate.
func TestIntegrationStandaloneContainer(t *testing.T) {
	work := os.Getenv("FW_IT_WORK")
	if work == "" {
		t.Skip("FW_IT_WORK not set")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer dc.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	data := filepath.Join(work, "fw-it-single-data")
	if err := os.MkdirAll(data, 0o700); err != nil {
		t.Fatal(err)
	}
	const name = "fw-it-single"
	remove := func() {
		_, _ = dc.ContainerRemove(context.Background(), name, client.ContainerRemoveOptions{Force: true})
	}
	t.Cleanup(func() {
		remove()
		_, _ = dc.VolumeRemove(context.Background(), "fw-it-single-vol", client.VolumeRemoveOptions{Force: true})
		_ = os.RemoveAll(data)
	})
	create := func() {
		t.Helper()
		c, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{
			Name: name,
			Config: &container.Config{Image: "busybox:1.37", Cmd: []string{"sleep", "3600"}, Env: []string{"FW_IT=1"},
				Labels: map[string]string{"fw-it": "1"}},
			HostConfig: &container.HostConfig{
				RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyUnlessStopped},
				Binds:         []string{data + ":/data:ro"},
				Mounts:        []mount.Mount{{Type: mount.TypeVolume, Source: "fw-it-single-vol", Target: "/vol"}},
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := dc.ContainerStart(ctx, c.ID, client.ContainerStartOptions{}); err != nil {
			t.Fatal(err)
		}
	}
	rd := &Reader{Scanner: &inventory.Scanner{API: dc, Hostname: os.Hostname}, NamePrefix: "fw-it-svc-"}
	read := func() *agentv1.DefinitionResult {
		t.Helper()
		scan, st, err := rd.Resolve(ctx, "container:"+name)
		if err != nil {
			t.Fatal(err)
		}
		if st.Kind != agentv1.StackKind_STACK_KIND_SINGLE_CONTAINER {
			t.Fatalf("kind %v", st.Kind)
		}
		res, err := rd.Read(ctx, "0193a1b2-0000-7000-8000-000000000001", scan, st, true)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}
	create()
	first := read()
	if first.GetDrift() != agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE || len(first.GetDockerDescription()) == 0 {
		t.Fatalf("single container read: %v", first)
	}
	remove()
	create()
	second := read()
	if !bytes.Equal(first.GetDockerDescription(), second.GetDockerDescription()) {
		t.Fatalf("description changed after recreate:\n%s\n%s", first.GetDockerDescription(), second.GetDockerDescription())
	}
	t.Logf("standalone description: %d bytes, stable across recreate", len(first.GetDockerDescription()))
}
