package restore

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"

	"ferryway/agent/internal/dockerfake"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func TestHostAccessRefused(t *testing.T) {
	a := hostAccess{Privileged: true, CapAdd: []string{"NET_BIND_SERVICE", "cap_chown", "SYS_ADMIN", "ALL"}, Devices: 1,
		DeviceCgroupRules: 1, PidMode: "host", IpcMode: "shareable", UsernsMode: "host",
		SecurityOpt: []string{"no-new-privileges:true", "seccomp:unconfined", "apparmor=unconfined", "label=disable", "label=user:x"}}
	want := []string{"cap_add ALL", "cap_add SYS_ADMIN", "device_cgroup_rules", "devices", "pid host", "privileged",
		"security_opt apparmor=unconfined", "security_opt label=disable", "security_opt seccomp=unconfined", "userns host"}
	if got := a.refused(); !slices.Equal(got, want) {
		t.Fatalf("got %v", got)
	}
	if got := (hostAccess{CapAdd: []string{"NET_RAW"}, PidMode: "container:x", SecurityOpt: []string{"no-new-privileges"}}).refused(); len(got) != 0 {
		t.Fatalf("got %v", got)
	}
}

func TestBindRefused(t *testing.T) {
	for _, c := range []struct {
		path string
		ro   bool
		want string
	}{
		{"/etc/localtime", true, ""},
		{"/etc/localtime", false, "system path"},
		{"/var/run/docker.sock", true, "docker socket"},
		{"/run", true, "docker socket"},
		{"/srv/wa10/docker.sock", true, "docker socket"}, // the agent's own socket mount
		{"/", true, "docker socket"},
		{"/proc", true, "system path"},
		{"/var/lib", true, "system path"},
		{"/var/lib/docker/volumes", true, "system path"},
		// Backed up like any bind (owner decision of 11 Dec); the directory itself is never
		// bound on recreate, and nothing below it read-write.
		{"/var/lib/containerd", true, "system path"},
		{"/var/lib/containerd", false, "system path"},
		{"/var/lib/containerd/io.containerd.content.v1.content", false, "system path"},
		{"/var/lib/containerd/io.containerd.content.v1.content", true, ""},
		{"/etc", true, ""},
		{"/etc", false, "system path"},
		{"/etc/ssl/certs", true, ""},
		{"/etc/cron.d", false, "system path"},
		{"/srv/wa10-app/data", false, ""},
		{"/home/wa10/app", false, ""},
		{"/home/wa10/.ssh", false, "system path"},
		{"/root/bin", false, "system path"},
		{"relative", true, "path"},
	} {
		if got := bindRefused(c.path, c.ro, "/var/lib/docker", "/srv/wa10/docker.sock"); got != c.want {
			t.Errorf("%s ro=%v: %q, want %q", c.path, c.ro, got, c.want)
		}
	}
}

func TestDescHostAccess(t *testing.T) {
	c := &DescContainer{Name: "wa10-x", Config: &container.Config{}, HostConfig: &container.HostConfig{
		Binds: []string{"/srv/wa10:/a", "/etc/localtime:/etc/localtime:ro", "named:/n", "/etc/wa10:/c:ro,z"},
		Mounts: []mount.Mount{{Type: mount.TypeBind, Source: "/srv/wa10-b", ReadOnly: true},
			{Type: mount.TypeVolume, VolumeOptions: &mount.VolumeOptions{DriverConfig: &mount.Driver{Name: "local",
				Options: map[string]string{"type": "none", "o": "bind", "device": "/etc"}}}},
			{Type: mount.TypeVolume, VolumeOptions: &mount.VolumeOptions{DriverConfig: &mount.Driver{Name: "local",
				Options: map[string]string{"type": "ext4", "device": "/dev/sda1"}}}}},
		Privileged: true}}
	a, uses := descHostAccess(c, map[string]bool{"wa10-x": true})
	if !a.Privileged || a.Devices != 1 {
		t.Fatalf("access %+v", a)
	}
	want := []hostUse{{"wa10-x", "/srv/wa10", false, false}, {"wa10-x", "/etc/localtime", true, false},
		{"wa10-x", "/etc/wa10", true, false}, {"wa10-x", "/srv/wa10-b", true, false}, {"wa10-x", "/etc", false, true}}
	if !slices.Equal(uses, want) {
		t.Fatalf("uses %+v", uses)
	}
	if got := checkUses(uses, "", ""); !slices.Equal(got, []string{"wa10-x: system path /etc"}) {
		t.Fatalf("refused %v", got)
	}
}

// composeConfigSample is the shape of "config --format json" from Compose 5.8.0
// (captured on this host from a test file; invented values).
const composeConfigSample = `{"name":"wa10-cc","services":{"app":{"cap_add":["NET_ADMIN","SYS_ADMIN"],"command":null,
"device_cgroup_rules":["c 1:3 mr"],"devices":[{"source":"/dev/null","target":"/dev/xnull","permissions":"rwm"}],
"environment":{"SECRET":"test-only-secret"},"image":"busybox:1.37","ipc":"host","pid":"host","privileged":true,
"security_opt":["seccomp=unconfined","no-new-privileges:true"],"userns_mode":"host","volumes":[
{"type":"bind","source":"/etc","target":"/hostetc","bind":{}},
{"type":"bind","source":"/var/run/docker.sock","target":"/var/run/docker.sock","read_only":true,"bind":{}},
{"type":"volume","source":"data","target":"/data","volume":{}},{"type":"volume","target":"/anon","volume":{"nocopy":true}}]},
"side":{"image":"busybox:1.37","network_mode":"host","depends_on":{"app":{"condition":"service_completed_successfully","required":true}}}},
"volumes":{"data":{"name":"wa10-cc_data","driver_opts":{"device":"/etc","o":"bind","type":"none"}},
"blk":{"name":"wa10-cc_blk","driver_opts":{"device":"/dev/sda1","type":"ext4"}},
"share":{"name":"wa10-cc_share","driver_opts":{"device":":/export","o":"addr=192.0.2.5","type":"nfs"}},
"ext":{"name":"wa10-ext","external":true}}}`

func TestParseComposeModel(t *testing.T) {
	m, err := parseComposeModel([]byte(composeConfigSample))
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"app: cap_add NET_ADMIN", "app: cap_add SYS_ADMIN", "app: device_cgroup_rules", "app: devices", "app: ipc host",
		"app: pid host", "app: privileged", "app: security_opt seccomp=unconfined", "app: userns host", "volume blk: device"}
	if !slices.Equal(m.Unsafe, want) {
		t.Fatalf("unsafe %v", m.Unsafe)
	}
	if !slices.Equal(m.Binds, []ComposeBind{{"app", "/etc", false}, {"app", "/var/run/docker.sock", true}}) {
		t.Fatalf("binds %+v", m.Binds)
	}
	if !slices.Equal(m.Volumes, []ComposeVol{{Name: "wa10-cc_blk"}, {Name: "wa10-cc_data", Device: "/etc"},
		{Name: "wa10-ext", External: true}, {Name: "wa10-cc_share"}}) {
		t.Fatalf("volumes %+v", m.Volumes)
	}
	if strings.Contains(strings.Join(m.Unsafe, ""), "test-only-secret") {
		t.Fatal("a value reached the model")
	}
}

func TestHelperComposeConfig(t *testing.T) {
	dir := t.TempDir()
	bin := fakeBin(t, dir, `echo "warning: test-only-secret" >&2; cat <<'JSON'
`+composeConfigSample+`
JSON`)
	req := &HelperRequest{Action: ActionComposeConfig, Compose: &HelperCompose{Project: "wa10-cc", WorkingDir: "/srv/wa10-cc",
		ConfigFiles: []string{"/srv/wa10-cc/compose.yaml"}}}
	res, lines, _ := runHelperMain(t, bin, req)
	if res.Error != "" || res.Config == nil || len(res.Config.Unsafe) == 0 || len(lines) != 1 {
		t.Fatalf("got %+v", res)
	}
	if strings.Contains(strings.Join(lines, ""), "test-only-secret") {
		t.Fatal("a value left the helper")
	}
	args, _ := os.ReadFile(filepath.Join(dir, "args"))
	if !strings.HasSuffix(strings.TrimSpace(string(args)), "-f /srv/wa10-cc/compose.yaml config --format json") {
		t.Fatalf("args %q", args)
	}
	res, _, _ = runHelperMain(t, fakeBin(t, t.TempDir(), `exit 15`), req)
	if res.Error != HErrCompose || res.What != "config" {
		t.Fatalf("got %+v", res)
	}
}

func TestResolveHost(t *testing.T) {
	root := t.TempDir()
	mk := func(p string) {
		if err := os.MkdirAll(filepath.Join(root, p), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	mk("srv/real/sub")
	mk("srv/empty")
	mk("etc/wa10")
	_ = os.WriteFile(filepath.Join(root, "srv/real/f"), []byte("x"), 0o600)
	_ = os.Symlink("/etc", filepath.Join(root, "srv/abs"))     // absolute: read from the host's root
	_ = os.Symlink("real/sub", filepath.Join(root, "srv/rel")) // relative to its folder
	_ = os.Symlink("../srv/loop2", filepath.Join(root, "srv/loop1"))
	_ = os.Symlink("../srv/loop1", filepath.Join(root, "srv/loop2"))
	for p, want := range map[string]PathInfo{
		"/srv/real":         {Real: "/srv/real", Exists: true, Dir: true},
		"/srv/empty":        {Real: "/srv/empty", Exists: true, Dir: true, Empty: true},
		"/srv/real/f":       {Real: "/srv/real/f", Exists: true},
		"/srv/missing/x":    {Real: "/srv/missing/x", Empty: true},
		"/srv/abs/wa10":     {Real: "/etc/wa10", Symlink: true, Exists: true, Dir: true, Empty: true},
		"/srv/rel":          {Real: "/srv/real/sub", Symlink: true, Exists: true, Dir: true, Empty: true},
		"/srv/real/f/below": {Real: "/srv/real/f/below", Error: true},
		"/srv/loop1/x":      {Real: "/srv/loop1", Symlink: true, Error: true},
		"/":                 {Real: "/", Exists: true, Dir: true},
	} {
		got := resolveHost(root, p)
		if p == "/srv/loop1/x" {
			if !got.Error || !got.Symlink {
				t.Errorf("%s: %+v", p, got)
			}
			continue
		}
		if got != want {
			t.Errorf("%s: %+v, want %+v", p, got, want)
		}
	}
}

func TestRecreateHostAccess(t *testing.T) {
	setup := func(t *testing.T, hc map[string]any) *harness {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		h.answer = dumpAnswer(bundleJSON(t, nil, descContainer("wa10-app-x-1", "busybox:1.37", projectLabels("wa10-app", "x", ""), hc, nil)))
		return h
	}
	refused := func(t *testing.T, h *harness, want ...string) {
		t.Helper()
		res, _ := h.do(recreateOp("u-"+randName(), agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING || !slices.Equal(r.GetUnsafeSettings(), want) {
			t.Fatalf("got %v", res)
		}
		if len(h.f.created) != 0 {
			t.Fatal("a container was created")
		}
	}
	t.Run("privileged and socket", func(t *testing.T) {
		h := setup(t, map[string]any{"NetworkMode": "bridge", "Privileged": true, "CapAdd": []string{"SYS_ADMIN"},
			"Binds": []string{"/var/run/docker.sock:/var/run/docker.sock:ro", "/etc/localtime:/etc/localtime:ro", "/srv/wa10:/d"}})
		refused(t, h, "wa10-app-x-1: cap_add SYS_ADMIN", "wa10-app-x-1: privileged", "wa10-app-x-1: docker socket /var/run/docker.sock")
	})
	t.Run("symlink to a protected path", func(t *testing.T) {
		h := setup(t, map[string]any{"NetworkMode": "bridge", "Binds": []string{"/srv/wa10-link:/d"}})
		base := h.answer
		h.answer = func(s *svcSpec) (*HelperResult, error) {
			if s.req.Action == ActionProbe {
				return &HelperResult{Paths: map[string]PathInfo{"/srv/wa10-link": {Real: "/etc", Symlink: true, Exists: true, Dir: true}}}, nil
			}
			return base(s)
		}
		refused(t, h, "wa10-app-x-1: system path /etc (from /srv/wa10-link)")
		if p := h.reqs[1]; p.req.Action != ActionProbe || p.mounts[0] != hostRootMount() || p.network {
			t.Fatalf("probe %+v", p)
		}
	})
	t.Run("bind-backed volume on a protected path", func(t *testing.T) {
		h := setup(t, map[string]any{"NetworkMode": "bridge", "Binds": []string{"wa10-app_cfg:/cfg"}})
		h.f.AddVolume(dockerfake.Volume("wa10-app_cfg", "local", map[string]string{"type": "none", "o": "bind", "device": "/etc/ssh"}, nil))
		refused(t, h, "wa10-app-x-1: system path /etc/ssh")
	})
	t.Run("compose model", func(t *testing.T) {
		h := newHarness(t)
		h.f.present["busybox:1.37"] = true
		files := map[string]string{"/srv/wa10-app/compose.yaml": "services: {}\n"}
		base := dumpAnswer(bundleJSON(t, composePart(files, map[string]string{"/srv/wa10-app/compose.yaml": "compose"}),
			descContainer("wa10-app-web-1", "busybox:1.37", projectLabels("wa10-app", "web", ""), nil, nil)))
		h.answer = func(s *svcSpec) (*HelperResult, error) {
			if s.req.Action == ActionComposeConfig {
				m, err := parseComposeModel([]byte(composeConfigSample))
				return &HelperResult{Config: m}, err
			}
			return base(s)
		}
		res, _ := h.do(recreateOp("u-c", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES))
		r := res.GetRestoreStackRecreate()
		if r.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING ||
			!slices.Contains(r.GetUnsafeSettings(), "app: privileged") || !slices.Contains(r.GetUnsafeSettings(), "app: system path /etc") ||
			!slices.Contains(r.GetUnsafeSettings(), "app: docker socket /var/run/docker.sock") ||
			!slices.Contains(r.GetUnsafeSettings(), "volume wa10-cc_data: system path /etc") {
			t.Fatalf("got %v", res)
		}
		if slices.Contains(h.actions(), ActionComposeUp) {
			t.Fatal("Compose up ran")
		}
	})
	t.Run("allowed", func(t *testing.T) {
		h := setup(t, map[string]any{"NetworkMode": "bridge", "CapAdd": []string{"NET_BIND_SERVICE"},
			"Binds": []string{"/etc/localtime:/etc/localtime:ro", "/srv/wa10:/d", "/etc/ssl/certs:/certs:ro"}})
		res, _ := h.do(recreateOp("u-ok", agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION))
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || h.f.created[0].HostConfig.MaskedPaths != nil {
			t.Fatalf("got %v", res)
		}
	})
}

var nameSeq int

func randName() string {
	nameSeq++
	return strings.Repeat("n", nameSeq%3+1) + string(rune('a'+nameSeq%26))
}

// The agent's own container holds the Docker socket: sharing its volumes or its PID or IPC
// namespace would hand the socket (or /proc/<pid>/root) to the recreated container.
func TestDescSharedWithOutsideContainer(t *testing.T) {
	names := map[string]bool{"wa10-app": true, "wa10-db": true}
	c := &DescContainer{Name: "wa10-app", Config: &container.Config{}, HostConfig: &container.HostConfig{
		VolumesFrom: []string{"wa10-db:ro", "ferryway-agent", "ferryway-agent:rw"},
		PidMode:     "container:ferryway-agent", IpcMode: "container:wa10-db"}}
	a, _ := descHostAccess(c, names)
	want := []string{"pid container:ferryway-agent", "volumes_from ferryway-agent"}
	if got := a.refused(); !slices.Equal(got, want) {
		t.Fatalf("got %v", got)
	}
	// Within the stack: allowed.
	c.HostConfig = &container.HostConfig{VolumesFrom: []string{"wa10-db"}, PidMode: "container:wa10-db", IpcMode: "shareable"}
	if a, _ := descHostAccess(c, names); len(a.refused()) != 0 {
		t.Fatalf("inside the stack: %v", a.refused())
	}
}

func TestCustomSecurityProfilesRefused(t *testing.T) {
	a := hostAccess{SecurityOpt: []string{`seccomp={"defaultAction":"SCMP_ACT_ALLOW"}`, "seccomp=builtin",
		"apparmor=docker-default", "apparmor:lenient-host-profile"}}
	want := []string{"security_opt apparmor custom profile", "security_opt seccomp custom profile"}
	got := a.refused()
	if !slices.Equal(got, want) {
		t.Fatalf("got %v", got)
	}
	if strings.Contains(strings.Join(got, ""), "SCMP_ACT_ALLOW") || strings.Contains(strings.Join(got, ""), "lenient") {
		t.Fatal("a profile value reached the list")
	}
}

// Compose 5.8.0 "config --format json" (captured on this host from a test file with
// volumes_from, service:/container: modes, and file secrets and configs; invented values).
const composeSharedSample = `{"configs":{"c1":{"name":"wa10-cc_c1","file":"/srv/wa10-cc/conf.txt"}},"name":"wa10-cc",
"secrets":{"s1":{"name":"wa10-cc_s1","file":"/var/run/docker.sock"}},
"services":{"app":{"image":"busybox:1.37","ipc":"container:ferryway-agent","pid":"service:side",
"secrets":[{"source":"s1","target":"/run/secrets/s1"}],"configs":[{"source":"c1"}],
"volumes_from":["side","side:ro","container:ferryway-agent:ro"]},
"side":{"image":"busybox:1.37","pid":"container:other","volumes_from":["missing"]}}}`

func TestComposeSharedWithOutside(t *testing.T) {
	m, err := parseComposeModel([]byte(composeSharedSample))
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"app: ipc container:ferryway-agent", "app: volumes_from container:ferryway-agent",
		"side: pid container:other", "side: volumes_from service:missing"}
	if !slices.Equal(m.Unsafe, want) {
		t.Fatalf("unsafe %v", m.Unsafe)
	}
	wantBinds := []ComposeBind{{"secret s1", "/var/run/docker.sock", true}, {"config c1", "/srv/wa10-cc/conf.txt", true}}
	if !slices.Equal(m.Binds, wantBinds) {
		t.Fatalf("binds %+v", m.Binds)
	}
	// A read-only bind of the socket still accepts connect(): refused in any mode.
	var uses []hostUse
	for _, b := range m.Binds {
		uses = append(uses, hostUse{owner: b.Service, path: b.Source, readOnly: b.ReadOnly})
	}
	if got := checkUses(uses, "/var/lib/docker", "/var/run/docker.sock"); !slices.Equal(got,
		[]string{"secret s1: docker socket /var/run/docker.sock"}) {
		t.Fatalf("refused %v", got)
	}
}
