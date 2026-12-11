package inventory

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/types/image"
	"google.golang.org/protobuf/proto"

	"ferryway/agent/internal/dockerfake"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Invented secrets planted in the fixtures; none may reach the inventory.
const (
	secretCIFS  = "fw-cifs-pass-0451"
	secretEnv   = "fw-env-secret-7302"
	secretLabel = "fw-label-secret-9917"
)

func composeLabels(project, service, wd string, extra map[string]string) map[string]string {
	m := map[string]string{
		LabelProject:         project,
		LabelService:         service,
		LabelWorkingDir:      wd,
		LabelConfigFiles:     wd + "/compose.yaml",
		LabelContainerNumber: "1",
		LabelOneoff:          "False",
		LabelConfigHash:      "hash-" + service,
		LabelVersion:         "5.8.0",
		LabelDependsOn:       "",
	}
	for k, v := range extra {
		m[k] = v
	}
	return m
}

func TestParseComposeK1Cases(t *testing.T) {
	// --env-file and --project-directory: working_dir differs from the config file's directory.
	cl := ParseCompose(map[string]string{
		LabelProject:         "fw-proj",
		LabelService:         "web",
		LabelWorkingDir:      "/srv/fw-proj",
		LabelConfigFiles:     "/opt/fw-defs/compose.yaml,/opt/fw-defs/compose.override.yaml",
		LabelEnvironmentFile: "/opt/fw-defs/prod.env",
		LabelContainerNumber: "2", // --scale web=2
		LabelOneoff:          "False",
		LabelDependsOn:       "init:service_completed_successfully:false,db:service_healthy:true",
		LabelConfigHash:      "abc",
		LabelVersion:         "5.8.0",
	})
	if cl.GetProject() != "fw-proj" || cl.GetWorkingDir() != "/srv/fw-proj" || cl.GetEnvironmentFile() != "/opt/fw-defs/prod.env" {
		t.Fatalf("labels %v", cl)
	}
	if len(cl.GetConfigFiles()) != 2 || cl.GetConfigFiles()[1] != "/opt/fw-defs/compose.override.yaml" {
		t.Fatalf("config files %v", cl.GetConfigFiles())
	}
	if cl.GetContainerNumber() != 2 || cl.GetOneoff() {
		t.Fatalf("number/oneoff %v", cl)
	}
	deps := cl.GetDependsOn()
	if len(deps) != 2 || deps[0].GetService() != "db" || deps[0].GetCondition() != "service_healthy" || !deps[0].GetRestart() ||
		deps[1].GetService() != "init" || deps[1].GetRestart() {
		t.Fatalf("depends_on not sorted/parsed: %v", deps)
	}
	if ConfigFilesSplitBroken(cl) {
		t.Fatal("absolute paths flagged")
	}
	if got := cl.GetEnvironmentFiles(); len(got) != 1 || got[0] != "/opt/fw-defs/prod.env" {
		t.Fatalf("environment files %v", got)
	}
	// Two --env-file flags: one label joined with "," (Compose 5.7.1 and 5.8.0).
	two := ParseCompose(map[string]string{LabelProject: "fw-proj", LabelConfigFiles: "/srv/fw-proj/compose.yaml",
		LabelEnvironmentFile: "/srv/fw-proj/a.env,/opt/fw-defs/b.env"})
	if got := two.GetEnvironmentFiles(); len(got) != 2 || got[0] != "/srv/fw-proj/a.env" || got[1] != "/opt/fw-defs/b.env" {
		t.Fatalf("environment files %v", got)
	}
	if ConfigFilesSplitBroken(two) {
		t.Fatal("two absolute env files flagged")
	}
	if !ConfigFilesSplitBroken(ParseCompose(map[string]string{LabelProject: "p", LabelConfigFiles: "/srv/c.yaml",
		LabelEnvironmentFile: "/srv/a,b.env"})) {
		t.Fatal("an env file path with a comma must be detected")
	}

	// Default .env: no environment_file label. One-off: no container number.
	one := ParseCompose(map[string]string{LabelProject: "fw-proj", LabelService: "web", LabelOneoff: "True",
		LabelConfigFiles: "/srv/a,b/compose.yaml"})
	if one.GetEnvironmentFile() != "" || one.GetContainerNumber() != 0 || !one.GetOneoff() {
		t.Fatalf("one-off %v", one)
	}
	if !ConfigFilesSplitBroken(one) {
		t.Fatal("a path with a comma must be detected")
	}
	// docker run container: no Compose labels.
	if ParseCompose(map[string]string{"maintainer": "x"}) != nil || ParseCompose(nil) != nil {
		t.Fatal("standalone container parsed as compose")
	}
	if got := SortDependsOnLabel("b:service_started:false,a:service_healthy:true"); got != "a:service_healthy:true,b:service_started:false" {
		t.Fatal(got)
	}
}

func TestSystemPath(t *testing.T) {
	cases := []struct {
		path, root string
		want       bool
		reason     string
	}{
		{"/", "", true, "/"},
		{"/proc", "", true, "/proc"},
		{"/proc/1/ns", "", true, "/proc"},
		{"/process", "", false, ""},
		{"/sys/fs/cgroup", "", true, "/sys"},
		{"/system", "", false, ""},
		{"/dev", "", true, "/dev"},
		{"/devices", "", false, ""},
		{"/run/docker.sock", "", true, "/run"},
		{"/var/run/docker.sock", "", true, "/run"},
		{"/var/run", "", true, "/run"},
		{"/var/running", "", false, ""},
		{"/etc/localtime", "", true, "/etc/localtime"},
		{"/etc/timezone", "", true, "/etc/timezone"},
		{"/etc/hosts", "", true, "/etc/hosts"},
		{"/etc/hostname", "", true, "/etc/hostname"},
		{"/etc/resolv.conf", "", true, "/etc/resolv.conf"},
		{"/etc", "", false, ""},
		{"/etc/hosts.d", "", false, ""},
		{"/var/lib/docker", "/var/lib/docker", true, "/var/lib/docker"},
		{"/var/lib/docker/volumes/fw-v/_data", "", true, "/var/lib/docker"},
		{"/var/lib/dockerd", "/var/lib/docker", false, ""},
		{"/srv/fw-docker/overlay2", "/srv/fw-docker", true, "/srv/fw-docker"},
		{"/var/lib/docker/x", "/srv/fw-docker", false, ""},
		// Not on the fixed list (design, open question 16): kept from the helper only.
		{"/var/lib/containerd", "", false, ""},
		{"/var/lib/containerd/io.containerd.content.v1.content", "", false, ""},
		{"/srv/fw-app/data", "", false, ""},
		{"/srv/fw-app/../../proc", "", true, "/proc"},
		{"/srv//fw-app/", "", false, ""},
	}
	for _, c := range cases {
		got, reason := SystemPath(c.path, c.root)
		if got != c.want || reason != c.reason {
			t.Errorf("%s (root %q): got %v %q, want %v %q", c.path, c.root, got, reason, c.want, c.reason)
		}
	}
	for _, c := range []struct {
		dir, root string
		want      bool
	}{
		{"/srv/fw-app", "", false},
		{"/var/lib/containerd/x", "", true},
		{"/srv/fw-docker/volumes/v/_data", "/srv/fw-docker", true}, // custom DockerRootDir
		{"/srv/fw-docker/volumes/v/_data", "", false},
		{"/var/run", "/srv/fw-docker", true},
		// A directory that holds a system path exposes it as well.
		{"/var", "", true},                // holds /var/lib/docker
		{"/var/lib", "", true},            // holds /var/lib/docker and /var/lib/containerd
		{"/srv", "/srv/fw-docker", true},  // holds the custom DockerRootDir
		{"/srv", "", false},               // nothing of the list below it
		{"/var/www/fw-app", "", false},    // a sibling of the Docker data dir
		{"/etc", "", true},                // holds /etc/hosts and the other exact /etc files
		{"/etc/fw-app", "", false},        // below /etc, holds nothing of the list
		{"/var/lib/docker-fw", "", false}, // a sibling name, not an ancestor
	} {
		if got := HelperRefused(c.dir, c.root); got != c.want {
			t.Errorf("HelperRefused(%s, %q) = %v", c.dir, c.root, got)
		}
	}
}

func TestVolumeKind(t *testing.T) {
	cases := []struct {
		driver string
		opts   map[string]string
		want   agentv1.VolumeKind
	}{
		{"local", nil, agentv1.VolumeKind_VOLUME_KIND_LOCAL},
		{"local", map[string]string{"type": "none", "o": "bind", "device": "/srv/fw-data"}, agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED},
		{"local", map[string]string{"type": "none", "o": "rbind,ro", "device": "/srv/fw-data"}, agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED},
		{"local", map[string]string{"type": "nfs", "o": "addr=192.0.2.5,ro", "device": ":/export"}, agentv1.VolumeKind_VOLUME_KIND_NFS},
		{"local", map[string]string{"type": "nfs4"}, agentv1.VolumeKind_VOLUME_KIND_NFS},
		{"local", map[string]string{"type": "cifs", "o": "username=u,password=" + secretCIFS}, agentv1.VolumeKind_VOLUME_KIND_CIFS},
		{"local", map[string]string{"type": "tmpfs", "device": "tmpfs"}, agentv1.VolumeKind_VOLUME_KIND_LOCAL},
		{"fw-plugin", nil, agentv1.VolumeKind_VOLUME_KIND_PLUGIN},
	}
	for _, c := range cases {
		if got := VolumeKind(c.driver, c.opts); got != c.want {
			t.Errorf("%s %v: got %v want %v", c.driver, c.opts, got, c.want)
		}
	}
}

func TestImageOrigin(t *testing.T) {
	if ImageOrigin(nil) != agentv1.ImageOrigin_IMAGE_ORIGIN_UNKNOWN {
		t.Fatal("nil identity (API < 1.53, classic store)")
	}
	if ImageOrigin(&image.Identity{}) != agentv1.ImageOrigin_IMAGE_ORIGIN_UNKNOWN {
		t.Fatal("empty identity")
	}
	if ImageOrigin(&image.Identity{Pull: []image.PullIdentity{{Repository: "docker.io/library/busybox"}}}) != agentv1.ImageOrigin_IMAGE_ORIGIN_PULLED {
		t.Fatal("pull")
	}
	if ImageOrigin(&image.Identity{Pull: []image.PullIdentity{{}}, Build: []image.BuildIdentity{{}}}) != agentv1.ImageOrigin_IMAGE_ORIGIN_BUILT {
		t.Fatal("build wins over pull")
	}
}

// fixture builds a node with a Compose project (two services, one scaled, one
// one-off), a standalone container, a Ferryway-labelled container and the
// agent itself (unlabelled, found by hostname).
func fixture() (*dockerfake.Engine, string) {
	e := dockerfake.New()
	agentID := dockerfake.ID("agent")
	dbID := dockerfake.ID("db")
	e.AddContainer(dockerfake.Container{ID: agentID, Name: "ferryway-agent", Image: "sha256:" + dockerfake.ID("agentimg"),
		Labels: map[string]string{}, Mounts: []dockerfake.Mount{{Type: "bind", Source: "/var/run/docker.sock", Destination: "/var/run/docker.sock", RW: true}}}.JSON())
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("caddy"), Name: "fw-central-caddy", Image: "sha256:" + dockerfake.ID("caddyimg"),
		Labels: map[string]string{LabelFerryway: "caddy", LabelProject: "fw-central", LabelService: "caddy"}}.JSON())
	e.AddContainer(dockerfake.Container{ID: dbID, Name: "fw-app-db-1", Image: "sha256:" + dockerfake.ID("pgimg"), ImageRef: "postgres:18",
		Labels: composeLabels("fw-app", "db", "/srv/fw-app", map[string]string{"traefik.auth": secretLabel}),
		Env:    []string{"POSTGRES_PASSWORD=" + secretEnv}, Health: "healthy", Restart: "unless-stopped",
		Mounts:   []dockerfake.Mount{{Type: "volume", Name: "fw-app_pgdata", Source: "/var/lib/docker/volumes/fw-app_pgdata/_data", Destination: "/var/lib/postgresql/data", RW: true}},
		Networks: map[string][]string{"fw-app_default": {"fw-app-db-1", "db"}}}.JSON())
	for i, n := range []string{"1", "2"} {
		e.AddContainer(dockerfake.Container{ID: dockerfake.ID("web" + n), Name: "fw-app-web-" + n, Image: "sha256:" + dockerfake.ID("webimg"), ImageRef: "fw-web:1",
			Labels: composeLabels("fw-app", "web", "/srv/fw-app", map[string]string{LabelContainerNumber: n, LabelDependsOn: "db:service_healthy:true"}),
			Mounts: []dockerfake.Mount{
				{Type: "bind", Source: "/srv/fw-app/static/", Destination: "/static", RW: false, Propagation: "rprivate"},
				{Type: "bind", Source: "/etc/localtime", Destination: "/etc/localtime", Propagation: "rprivate"},
			},
			Networks: map[string][]string{"fw-app_default": {"web"}},
			Ports:    map[string][][2]string{"80/tcp": {{"192.0.2.20", fmt.Sprint(8080 + i)}}},
			Created:  fmt.Sprintf("2026-12-0%dT10:00:00Z", i+1)}.JSON())
	}
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("run1"), Name: "fw-app-web-run-0a1b2c", Image: "sha256:" + dockerfake.ID("webimg"),
		Labels: composeLabels("fw-app", "web", "/srv/fw-app", map[string]string{LabelOneoff: "True", LabelContainerNumber: ""}), Status: "exited"}.JSON())
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("single"), Name: "fw-single", Image: "sha256:" + dockerfake.ID("bbimg"), ImageRef: "busybox:1.37",
		Labels: map[string]string{"maintainer": secretLabel}, Restart: "on-failure", MaxRetry: 3,
		NetworkMode: "container:" + dbID,
		Mounts:      []dockerfake.Mount{{Type: "bind", Source: "/srv/fw-single", Destination: "/data", RW: true}, {Type: "tmpfs", Destination: "/cache"}}}.JSON())

	e.AddVolume(dockerfake.Volume("fw-app_pgdata", "local", nil, map[string]string{LabelProject: "fw-app", LabelVolume: "pgdata"}))
	e.AddVolume(dockerfake.Volume("fw-cifs", "local", map[string]string{"type": "cifs", "o": "username=fw,password=" + secretCIFS, "device": "//192.0.2.7/share"}, nil))
	e.AddVolume(dockerfake.Volume("fw-bindvol", "local", map[string]string{"type": "none", "o": "bind", "device": "/srv/fw-bind"}, nil))
	e.AddVolume(dockerfake.Volume(strings.Repeat("ab", 32), "local", nil, nil))
	e.AddNetwork(dockerfake.Network("n1", "fw-app_default", "bridge", map[string]string{LabelProject: "fw-app", LabelNetwork: "default"}, nil,
		[]map[string]string{{"Subnet": "192.0.2.0/24"}}))
	e.AddNetwork(dockerfake.Network("n2", "fw-mac", "macvlan", nil, map[string]string{"parent": "eth0"},
		[]map[string]string{{"Subnet": "198.51.100.0/24", "Gateway": "198.51.100.1", "IPRange": "198.51.100.128/25"}}))
	e.AddImage([]byte(`{"Id":"sha256:` + dockerfake.ID("pgimg") + `","RepoTags":["postgres:18"],"RepoDigests":["postgres@sha256:` + dockerfake.ID("pgdig") + `"],"Created":"2026-11-01T00:00:00Z","Size":123,"Identity":{"Pull":[{"Repository":"docker.io/library/postgres"}]}}`))
	e.AddImage([]byte(`{"Id":"sha256:` + dockerfake.ID("webimg") + `","RepoTags":["fw-web:1"],"RepoDigests":[],"Size":7}`))
	return e, agentID[:12]
}

func collect(t *testing.T, e *dockerfake.Engine, hostname string) *Result {
	t.Helper()
	c := &Collector{Scanner: &Scanner{API: e, Hostname: func() (string, error) { return hostname, nil }},
		Now: func() time.Time { return time.UnixMilli(1_700_000_000_000) }}
	res, err := c.Collect(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	return res
}

func TestCollectGroupingAndExclusion(t *testing.T) {
	e, hostname := fixture()
	res := collect(t, e, hostname)
	if res.Excluded != 2 {
		t.Fatalf("excluded %d, want the labelled container and the agent", res.Excluded)
	}
	if len(res.Warnings) != 0 {
		t.Fatalf("warnings %v", res.Warnings)
	}
	if res.Host.GetImageStore() != "containerd" || res.Host.GetDockerRootDir() != "/var/lib/docker" || res.Host.GetApiVersion() != "1.57" {
		t.Fatalf("host %v", res.Host)
	}
	if len(res.Stacks) != 2 {
		t.Fatalf("stacks %v", res.Stacks)
	}
	app, single := res.Stacks[0], res.Stacks[1]
	if app.GetKey() != "compose:fw-app" || app.GetKind() != agentv1.StackKind_STACK_KIND_COMPOSE_PROJECT || len(app.GetContainers()) != 4 {
		t.Fatalf("compose stack %v", app)
	}
	if single.GetKey() != "container:fw-single" || single.GetKind() != agentv1.StackKind_STACK_KIND_SINGLE_CONTAINER || single.GetName() != "fw-single" {
		t.Fatalf("single stack %v", single)
	}
	sc := single.GetContainers()[0]
	if sc.GetCompose() != nil || sc.GetRestartPolicy() != "on-failure" || sc.GetRestartMaxRetries() != 3 {
		t.Fatalf("single container %v", sc)
	}
	if sc.GetNetworkMode() != "container:fw-app-db-1" {
		t.Fatalf("network mode %q", sc.GetNetworkMode())
	}
	if len(sc.GetMounts()) != 2 || sc.GetMounts()[0].GetType() != agentv1.MountType_MOUNT_TYPE_TMPFS {
		t.Fatalf("mounts %v", sc.GetMounts())
	}

	byName := map[string]*agentv1.InvContainer{}
	for _, c := range app.GetContainers() {
		byName[c.GetName()] = c
	}
	db := byName["fw-app-db-1"]
	if db.GetHealth() != "healthy" || db.GetImageRef() != "postgres:18" || db.GetState() != "running" || db.GetNetworks()[0] != "fw-app_default" {
		t.Fatalf("db %v", db)
	}
	if db.GetMounts()[0].GetType() != agentv1.MountType_MOUNT_TYPE_VOLUME || db.GetMounts()[0].GetSource() != "fw-app_pgdata" {
		t.Fatalf("db mounts %v", db.GetMounts())
	}
	run := byName["fw-app-web-run-0a1b2c"]
	if !run.GetCompose().GetOneoff() || run.GetState() != "exited" {
		t.Fatalf("one-off %v", run)
	}
	web := byName["fw-app-web-2"]
	if web.GetCompose().GetContainerNumber() != 2 || web.GetCompose().GetDependsOn()[0].GetService() != "db" {
		t.Fatalf("web %v", web.GetCompose())
	}
	m := web.GetMounts()
	if m[0].GetDestination() != "/etc/localtime" || !m[0].GetSystemPath() || m[0].GetSystemReason() != "/etc/localtime" {
		t.Fatalf("system bind %v", m[0])
	}
	if m[1].GetSource() != "/srv/fw-app/static" || m[1].GetSystemPath() || !m[1].GetReadOnly() || m[1].GetPropagation() != "rprivate" {
		t.Fatalf("user bind %v", m[1])
	}
	if p := web.GetPorts(); len(p) != 1 || p[0].GetHostIp() != "192.0.2.20" || p[0].GetHostPort() != 8081 || p[0].GetContainerPort() != 80 || p[0].GetProtocol() != "tcp" {
		t.Fatalf("ports %v", p)
	}

	vols := map[string]*agentv1.InvVolume{}
	for _, v := range res.Volumes {
		vols[v.GetName()] = v
	}
	if vols["fw-cifs"].GetKind() != agentv1.VolumeKind_VOLUME_KIND_CIFS || vols["fw-cifs"].GetBindDevice() != "" {
		t.Fatalf("cifs %v", vols["fw-cifs"])
	}
	if vols["fw-bindvol"].GetKind() != agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED || vols["fw-bindvol"].GetBindDevice() != "/srv/fw-bind" {
		t.Fatalf("bind-backed %v", vols["fw-bindvol"])
	}
	if !vols[strings.Repeat("ab", 32)].GetAnonymous() || vols["fw-app_pgdata"].GetComposeVolume() != "pgdata" {
		t.Fatal("anonymous / compose volume")
	}
	if len(res.Networks) != 2 || res.Networks[0].GetComposeProject() != "fw-app" || res.Networks[0].GetIpam()[0].GetGateway() != "" {
		t.Fatalf("networks %v (an unreported gateway stays empty)", res.Networks)
	}
	if mac := res.Networks[1]; mac.GetParent() != "eth0" || mac.GetIpam()[0].GetIpRange() != "198.51.100.128/25" {
		t.Fatalf("macvlan %v", mac)
	}
	// Images used by included containers only; the busybox image is unknown to the fake (skipped).
	if len(res.Images) != 2 || res.Images[0].GetOrigin() != agentv1.ImageOrigin_IMAGE_ORIGIN_PULLED ||
		res.Images[1].GetOrigin() != agentv1.ImageOrigin_IMAGE_ORIGIN_UNKNOWN {
		t.Fatalf("images %v", res.Images)
	}

	// No secret, env value, non-Compose label or volume option in the message.
	chunks, err := Chunks(res, NewID(), "op-1", 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range chunks {
		b, _ := proto.Marshal(c)
		for _, s := range []string{secretCIFS, secretEnv, secretLabel, "POSTGRES_PASSWORD", "traefik.auth", "username="} {
			if bytes.Contains(b, []byte(s)) {
				t.Fatalf("inventory contains %q", s)
			}
		}
	}
}

func TestOwnContainerByLabelAndMissing(t *testing.T) {
	e := dockerfake.New()
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("agentx"), Name: "ferryway-agent", Hostname: "node-example",
		Labels: map[string]string{LabelFerryway: "agent"}}.JSON())
	e.AddContainer(dockerfake.Container{ID: dockerfake.ID("other"), Name: "fw-other", Hostname: "node-example"}.JSON())
	s, err := (&Scanner{API: e, Hostname: func() (string, error) { return "node-example", nil }}).Scan(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if s.Own == nil || s.Own.Name != "ferryway-agent" || s.Excluded != 1 || len(s.Stacks) != 1 {
		t.Fatalf("own %v excluded %d stacks %d", s.Own, s.Excluded, len(s.Stacks))
	}

	s, err = (&Scanner{API: e, Hostname: func() (string, error) { return "", errors.New("no hostname") }}).Scan(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if s.Own != nil || len(s.Warnings) != 1 || s.Warnings[0] != WarnOwnContainerNotFound || s.Excluded != 1 {
		t.Fatalf("own %v warnings %v", s.Own, s.Warnings)
	}
}

func TestScanSkipsVanishedContainer(t *testing.T) {
	e, hostname := fixture()
	e.InspectErr[dockerfake.ID("single")] = fmt.Errorf("gone: %w", errNotFoundForTest{})
	s, err := (&Scanner{API: e, Hostname: func() (string, error) { return hostname, nil }}).Scan(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if s.Stack("container:fw-single") != nil || s.Stack("compose:fw-app") == nil {
		t.Fatal("vanished container must be skipped")
	}
	if len(s.Warnings) != 0 {
		t.Fatalf("not-found is not a warning: %v", s.Warnings)
	}
}

type errNotFoundForTest struct{}

func (errNotFoundForTest) Error() string { return "not found" }
func (errNotFoundForTest) NotFound()     {}

func TestAPIBelowMinimumWarning(t *testing.T) {
	e, hostname := fixture()
	e.APIVersion = "1.47"
	res := collect(t, e, hostname)
	if len(res.Warnings) != 1 || res.Warnings[0] != WarnAPIBelowMinimum {
		t.Fatalf("warnings %v", res.Warnings)
	}
	e.APIVersion = "1.48"
	if res := collect(t, e, hostname); len(res.Warnings) != 0 || res.Host.GetApiVersion() != "1.48" {
		t.Fatalf("1.48 is supported: %v", res.Warnings)
	}
}

func TestImageStore(t *testing.T) {
	if imageStore("overlay2", nil) != "overlay2" {
		t.Fatal("classic store (Engine 28, K8)")
	}
	if imageStore("overlayfs", [][2]string{{"driver-type", "io.containerd.snapshotter.v1"}}) != "containerd" {
		t.Fatal("containerd store")
	}
}

func bigResult(stacks int) *Result {
	res := &Result{TakenAt: time.UnixMilli(1_700_000_000_000), Host: &agentv1.InventoryHost{DockerRootDir: "/var/lib/docker"},
		Warnings: []string{"w"}, Excluded: 1}
	for i := range stacks {
		st := &agentv1.InvStack{Key: fmt.Sprintf("compose:fw-p%05d", i), Kind: agentv1.StackKind_STACK_KIND_COMPOSE_PROJECT}
		for j := range 4 {
			st.Containers = append(st.Containers, &agentv1.InvContainer{
				Id: dockerfake.ID(fmt.Sprint(i, j)), Name: fmt.Sprintf("fw-p%05d-c%d", i, j), ImageRef: strings.Repeat("r", 200),
				Compose: &agentv1.ComposeLabels{Project: st.Key, WorkingDir: "/srv/" + strings.Repeat("d", 300)},
			})
		}
		res.Stacks = append(res.Stacks, st)
	}
	for i := range 500 {
		res.Volumes = append(res.Volumes, &agentv1.InvVolume{Name: fmt.Sprintf("fw-v%04d", i)})
		res.Networks = append(res.Networks, &agentv1.InvNetwork{Name: fmt.Sprintf("fw-n%04d", i)})
		res.Images = append(res.Images, &agentv1.InvImage{Id: fmt.Sprintf("sha256:%064d", i)})
	}
	return res
}

func TestChunksAtThreeMiB(t *testing.T) {
	res := bigResult(2500) // over 3 MiB
	id := NewID()
	chunks, err := Chunks(res, id, "op-1", 0)
	if err != nil {
		t.Fatal(err)
	}
	if len(chunks) < 2 || proto.Size(chunks[0]) < MaxChunkBytes-8<<10 {
		t.Fatalf("expected full chunks, got %d (first %d bytes)", len(chunks), proto.Size(chunks[0]))
	}
	var stacks, vols, nets, imgs int
	for i, c := range chunks {
		if n := proto.Size(c); n > MaxChunkBytes {
			t.Fatalf("chunk %d is %d bytes", i, n)
		}
		f := &agentv1.Frame{Body: &agentv1.Frame_Inventory{Inventory: c}}
		if proto.Size(f) > 4<<20 {
			t.Fatal("frame over 4 MiB")
		}
		if c.GetChunkIndex() != uint32(i) || c.GetChunkCount() != uint32(len(chunks)) || c.GetInventoryId() != id || c.GetOperationId() != "op-1" {
			t.Fatalf("chunk header %d", i)
		}
		if (i == 0) != (c.GetHost() != nil) || (i == 0) != (len(c.GetWarnings()) == 1) {
			t.Fatalf("host/warnings only in chunk 0 (chunk %d)", i)
		}
		stacks += len(c.GetStacks())
		vols += len(c.GetVolumes())
		nets += len(c.GetNetworks())
		imgs += len(c.GetImages())
	}
	if stacks != 2500 || vols != 500 || nets != 500 || imgs != 500 {
		t.Fatalf("items lost: %d %d %d %d", stacks, vols, nets, imgs)
	}
	// Order is kept across chunks.
	if chunks[0].GetStacks()[0].GetKey() != "compose:fw-p00000" {
		t.Fatal("order")
	}
}

func TestChunksSmallAndOversize(t *testing.T) {
	res := bigResult(1)
	chunks, err := Chunks(res, "id", "", 0)
	if err != nil || len(chunks) != 1 || chunks[0].GetChunkCount() != 1 {
		t.Fatalf("single chunk: %v %d", err, len(chunks))
	}
	if _, err := Chunks(res, "id", "", 1024); err == nil {
		t.Fatal("an item over the limit must fail")
	}
	// Exactly at the boundary: every chunk stays within the limit.
	limit := 64 << 10
	chunks, err = Chunks(bigResult(200), "id", "", limit)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range chunks {
		if proto.Size(c) > limit {
			t.Fatalf("chunk of %d bytes over %d", proto.Size(c), limit)
		}
	}
}

func TestNewID(t *testing.T) {
	a, b := NewID(), NewID()
	if a == b || len(a) != 36 || a[14] != '4' {
		t.Fatalf("ids %q %q", a, b)
	}
}
