package migration

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/client"
	"github.com/opencontainers/go-digest"
	"google.golang.org/protobuf/encoding/protojson"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

// fakeAPI completes dockerfake with the calls of this package; removals are recorded.
type fakeAPI struct {
	*dockerfake.Engine
	mu      sync.Mutex
	calls   []string
	dist    map[string]error // DistributionInspect answer per reference
	volRmEr map[string]error
	tags    map[string]string // reference -> image id
	// before runs ahead of a removal, with its call name (outside the lock).
	before func(call string)
	loads  int
	save   func() io.ReadCloser // ImageSave's stream
}

func (f *fakeAPI) ImageInspect(ctx context.Context, ref string, o ...client.ImageInspectOption) (client.ImageInspectResult, error) {
	if id, ok := f.tags[ref]; ok {
		ref = id
	}
	return f.Engine.ImageInspect(ctx, ref, o...)
}

func (f *fakeAPI) call(c string) {
	if f.before != nil {
		f.before(c)
	}
	f.mu.Lock()
	f.calls = append(f.calls, c)
	f.mu.Unlock()
}

func (f *fakeAPI) VolumeCreate(context.Context, client.VolumeCreateOptions) (client.VolumeCreateResult, error) {
	return client.VolumeCreateResult{}, errors.New("unused")
}
func (f *fakeAPI) NetworkCreate(context.Context, string, client.NetworkCreateOptions) (client.NetworkCreateResult, error) {
	return client.NetworkCreateResult{}, errors.New("unused")
}
func (f *fakeAPI) ContainerUpdate(context.Context, string, client.ContainerUpdateOptions) (client.ContainerUpdateResult, error) {
	return client.ContainerUpdateResult{}, errors.New("unused")
}
func (f *fakeAPI) ContainerCreate(context.Context, client.ContainerCreateOptions) (client.ContainerCreateResult, error) {
	return client.ContainerCreateResult{}, errors.New("unused")
}
func (f *fakeAPI) ContainerStart(context.Context, string, client.ContainerStartOptions) (client.ContainerStartResult, error) {
	return client.ContainerStartResult{}, errors.New("unused")
}
func (f *fakeAPI) ContainerStop(context.Context, string, client.ContainerStopOptions) (client.ContainerStopResult, error) {
	return client.ContainerStopResult{}, errors.New("unused")
}
func (f *fakeAPI) ContainerAttach(context.Context, string, client.ContainerAttachOptions) (client.ContainerAttachResult, error) {
	return client.ContainerAttachResult{}, errors.New("unused")
}
func (f *fakeAPI) ContainerWait(context.Context, string, client.ContainerWaitOptions) client.ContainerWaitResult {
	return client.ContainerWaitResult{}
}
func (f *fakeAPI) ContainerKill(context.Context, string, client.ContainerKillOptions) (client.ContainerKillResult, error) {
	return client.ContainerKillResult{}, nil
}
func (f *fakeAPI) ContainerRemove(ctx context.Context, id string, _ client.ContainerRemoveOptions) (client.ContainerRemoveResult, error) {
	if _, err := f.ContainerInspect(ctx, id, client.ContainerInspectOptions{}); err != nil {
		return client.ContainerRemoveResult{}, err
	}
	f.call("rm container " + id)
	f.Remove(id)
	return client.ContainerRemoveResult{}, nil
}
func (f *fakeAPI) ImagePull(context.Context, string, client.ImagePullOptions) (client.ImagePullResponse, error) {
	return nil, errors.New("unused")
}
func (f *fakeAPI) DistributionInspect(_ context.Context, ref string, _ client.DistributionInspectOptions) (client.DistributionInspectResult, error) {
	if err := f.dist[ref]; err != nil {
		return client.DistributionInspectResult{}, err
	}
	var r client.DistributionInspectResult
	r.Descriptor.Digest = digest.Digest("sha256:" + strings.Repeat("d", 64))
	return r, nil
}
func (f *fakeAPI) ImageSave(context.Context, []string, ...client.ImageSaveOption) (client.ImageSaveResult, error) {
	if f.save != nil {
		return f.save(), nil
	}
	return nil, errors.New("unused")
}
func (f *fakeAPI) ImageLoad(context.Context, io.Reader, ...client.ImageLoadOption) (client.ImageLoadResult, error) {
	f.mu.Lock()
	f.loads++
	f.mu.Unlock()
	return nil, errors.New("unused")
}
func (f *fakeAPI) ImageRemove(context.Context, string, client.ImageRemoveOptions) (client.ImageRemoveResult, error) {
	return client.ImageRemoveResult{}, nil
}

// As the real client, the calls of a removal fail once their context ended.
func (f *fakeAPI) VolumeInspect(ctx context.Context, name string, o client.VolumeInspectOptions) (client.VolumeInspectResult, error) {
	if err := ctx.Err(); err != nil {
		return client.VolumeInspectResult{}, err
	}
	return f.Engine.VolumeInspect(ctx, name, o)
}
func (f *fakeAPI) NetworkInspect(ctx context.Context, name string, o client.NetworkInspectOptions) (client.NetworkInspectResult, error) {
	if err := ctx.Err(); err != nil {
		return client.NetworkInspectResult{}, err
	}
	return f.Engine.NetworkInspect(ctx, name, o)
}
func (f *fakeAPI) VolumeRemove(ctx context.Context, name string, _ client.VolumeRemoveOptions) (client.VolumeRemoveResult, error) {
	if err := ctx.Err(); err != nil {
		return client.VolumeRemoveResult{}, err
	}
	if err := f.volRmEr[name]; err != nil {
		return client.VolumeRemoveResult{}, err
	}
	f.call("rm volume " + name)
	f.Remove(name)
	return client.VolumeRemoveResult{}, nil
}
func (f *fakeAPI) NetworkRemove(_ context.Context, name string, _ client.NetworkRemoveOptions) (client.NetworkRemoveResult, error) {
	f.call("rm network " + name)
	f.Remove(name)
	return client.NetworkRemoveResult{}, nil
}

type harness struct {
	t      *testing.T
	f      *fakeAPI
	o      *Ops
	r      *restore.Executor
	probes []*svcSpec
	reply  func(s *svcSpec) (*HelperResult, error)
}

func newHarness(t *testing.T) *harness {
	f := &fakeAPI{Engine: dockerfake.New(), dist: map[string]error{}, volRmEr: map[string]error{}, tags: map[string]string{}}
	f.SysInfo.Architecture, f.SysInfo.OSType = "x86_64", "linux"
	h := &harness{t: t, f: f}
	scanner := &inventory.Scanner{API: f, Hostname: func() (string, error) { return "fw-agent-host", nil }}
	ca := testpki.NewCA(t)
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, "node-example", time.Now().Add(-time.Hour), time.Now().Add(time.Hour))
	h.r = &restore.Executor{API: f, Scanner: scanner, Identity: func() (*state.Identity, error) {
		return &state.Identity{NodeID: "node-example", Key: key, Cert: cert, CertPEM: testpki.CertPEM(cert), CA: ca.Cert}, nil
	}}
	h.o = &Ops{R: h.r, API: f, Scanner: scanner, NodeID: func() string { return "node-example" }, HelperImage: "fw-helper",
		probe: func(_ context.Context, s *svcSpec) (*HelperResult, error) {
			h.probes = append(h.probes, s)
			if h.reply != nil {
				return h.reply(s)
			}
			return &HelperResult{}, nil
		}}
	h.o.Register()
	return h
}

// do runs one operation and returns its result (or the rejection).
func (h *harness) do(op *agentv1.Operation) (*agentv1.OperationResult, *agentv1.OperationRejected) {
	h.t.Helper()
	op.OperationId = fmt.Sprintf("op-%d", time.Now().UnixNano())
	op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
	var res *agentv1.OperationResult
	var rej *agentv1.OperationRejected
	h.r.Handle(context.Background(), op, func(f *agentv1.Frame) error {
		if r := f.GetOperationResult(); r != nil {
			res = r
		}
		if r := f.GetOperationRejected(); r != nil {
			rej = r
		}
		return nil
	})
	return res, rej
}

// created records networks as made by this agent (restore.network.create does it).
func (h *harness) created(ids ...string) {
	h.t.Helper()
	if h.r.StateDir == "" {
		h.r.StateDir = h.t.TempDir()
	}
	dir := filepath.Join(h.r.StateDir, "created-networks")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		h.t.Fatal(err)
	}
	for _, id := range ids {
		if err := os.WriteFile(filepath.Join(dir, id), nil, 0o600); err != nil {
			h.t.Fatal(err)
		}
	}
}

func mustJSON(t *testing.T, m *agentv1.OperationResult) string {
	b, err := protojson.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// withFixedIPv4 sets the IPAMConfig of one network endpoint of a container document.
func withFixedIPv4(raw []byte, net, ip string) []byte {
	var m map[string]any
	_ = json.Unmarshal(raw, &m)
	m["NetworkSettings"].(map[string]any)["Networks"].(map[string]any)[net].(map[string]any)["IPAMConfig"] = map[string]any{"IPv4Address": ip}
	b, _ := json.Marshal(m)
	return b
}

const (
	imgWeb   = "sha256:" + "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"
	imgWeb2  = "sha256:" + "b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2"
	imgLocal = "sha256:" + "c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3"
)

func addSourceStack(f *fakeAPI) {
	labels := func(svc string) map[string]string {
		return map[string]string{inventory.LabelProject: "fw-app", inventory.LabelService: svc}
	}
	web := dockerfake.Container{ID: dockerfake.ID("web"), Name: "fw-app-web-1", Image: imgWeb, ImageRef: "example/web:1",
		Labels: labels("web"), Networks: map[string][]string{"fw-app_default": nil, "fw-lan": nil},
		Mounts: []dockerfake.Mount{{Type: "volume", Name: "fw-app_data", Destination: "/data", RW: true},
			{Type: "bind", Source: "/srv/fw-app/conf", Destination: "/conf"}}}
	f.AddContainer(withFixedIPv4(web.JSON(), "fw-lan", "192.0.2.50"))
	// Rebuilt locally after the container was created: the tag names another image now.
	job := dockerfake.Container{ID: dockerfake.ID("job"), Name: "fw-app-job-1", Image: imgWeb2, ImageRef: "example/local-app:1",
		Labels: labels("job"), Networks: map[string][]string{"fw-app_default": nil}, Status: "exited"}
	f.AddContainer(job.JSON())
	mon := dockerfake.Container{ID: dockerfake.ID("mon"), Name: "fw-app-mon-1", Image: imgWeb, ImageRef: "example/web:1",
		Labels: labels("mon"), NetworkMode: "host"}
	f.AddContainer(mon.JSON())
	f.AddImage([]byte(`{"Id":"` + imgWeb + `","RepoDigests":["example/web@sha256:` + strings.Repeat("e", 64) +
		`"],"Size":1000,"Os":"linux","Architecture":"amd64"}`))
	f.AddImage([]byte(`{"Id":"` + imgLocal + `","Size":500,"Os":"linux","Architecture":"amd64"}`))
	f.tags["example/web:1"] = imgWeb
	f.tags["example/local-app:1"] = imgLocal // rebuilt: the job still runs imgWeb2
	f.AddNetwork(dockerfake.Network("net-d", "fw-app_default", "bridge",
		map[string]string{inventory.LabelProject: "fw-app", inventory.LabelNetwork: "default"}, nil,
		[]map[string]string{{"Subnet": "198.51.100.0/24", "Gateway": "198.51.100.1"}}))
	f.AddNetwork(dockerfake.Network("net-l", "fw-lan", "macvlan", nil, map[string]string{"parent": "eth0"},
		[]map[string]string{{"Subnet": "192.0.2.0/24"}}))
}

func TestSourceCheck(t *testing.T) {
	h := newHarness(t)
	addSourceStack(h.f)
	h.reply = func(s *svcSpec) (*HelperResult, error) {
		return &HelperResult{Sizes: map[string]SizeOut{"v:fw-app_data": {Bytes: 4096, Files: 3, Measured: true},
			"b:/srv/fw-app/conf": {Bytes: 12, Files: 1, Measured: true}}}, nil
	}
	op := &agentv1.Operation{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{
		MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{StackKey: "compose:fw-app", Volumes: []string{"fw-app_data"},
			Binds: []string{"/srv/fw-app/conf"}}}}
	res, rej := h.do(op)
	if rej != nil {
		t.Fatalf("rejected %v", rej)
	}
	r := res.GetMigrationSourceCheck()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NONE {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	if r.GetPlatform() != "linux/amd64" || !slices.Equal(r.GetHostNetworkContainers(), []string{"fw-app-mon-1"}) {
		t.Fatalf("platform/host %s", mustJSON(t, res))
	}
	if len(r.GetItems()) != 2 || r.GetItems()[0].GetBytes() != 4096 || !r.GetItems()[1].GetMeasured() {
		t.Fatalf("items %v", r.GetItems())
	}
	// The probe: host / and the volume read-only, DAC_READ_SEARCH, no network.
	s := h.probes[0]
	if s.network != "" || !slices.Equal(s.caps, []string{"DAC_READ_SEARCH"}) || len(s.mounts) != 2 || !s.mounts[0].ReadOnly ||
		!s.mounts[1].ReadOnly || s.mounts[1].Source != "fw-app_data" {
		t.Fatalf("probe %+v", s)
	}
	if len(r.GetNetworks()) != 2 {
		t.Fatalf("networks %v", r.GetNetworks())
	}
	def, lan := r.GetNetworks()[0], r.GetNetworks()[1]
	if def.GetExternal() || def.GetSpec().GetIpam()[0].GetGateway() != "198.51.100.1" || !lan.GetExternal() ||
		lan.GetSpec().GetOptions()["parent"] != "eth0" || lan.GetSpec().EnableIpv4 == nil {
		t.Fatalf("networks %v", r.GetNetworks())
	}
	if fa := r.GetFixedAddresses(); len(fa) != 1 || fa[0].GetIpv4() != "192.0.2.50" || fa[0].GetNetwork() != "fw-lan" {
		t.Fatalf("fixed %v", fa)
	}
	imgs := map[string]*agentv1.MigrationImageFact{}
	for _, i := range r.GetImages() {
		imgs[i.GetReference()] = i
	}
	if w := imgs["example/web:1"]; !w.GetMatchesContainers() || w.GetImageId() != imgWeb || len(w.GetContainers()) != 2 || w.GetSizeBytes() != 1000 {
		t.Fatalf("web %v", w)
	}
	if l := imgs["example/local-app:1"]; l.GetMatchesContainers() {
		t.Fatalf("rebuilt image matches %v", l)
	}

	// An item outside the stack fails, nothing probed.
	h.probes = nil
	op.GetMigrationSourceCheck().Volumes = []string{"fw-other"}
	res, _ = h.do(op)
	if res.GetMigrationSourceCheck().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_IN_STACK || len(h.probes) != 0 {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	op.GetMigrationSourceCheck().StackKey = "compose:fw-gone"
	if res, _ = h.do(op); res.GetMigrationSourceCheck().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_STACK_UNKNOWN {
		t.Fatalf("got %s", mustJSON(t, res))
	}
}

func TestCheck(t *testing.T) {
	h := newHarness(t)
	// The arrival node: a running container on 8080, a volume of an earlier attempt, one with
	// data, one empty, one with another driver; a bridge network overlapping nothing.
	other := dockerfake.Container{ID: dockerfake.ID("oth"), Name: "fw-other-1", Image: imgWeb, ImageRef: "example/web:1",
		Ports: map[string][][2]string{"8080/tcp": {{"", "8080"}}}, Networks: map[string][]string{"bridge": nil}}
	h.f.AddContainer(other.JSON())
	h.f.AddImage([]byte(`{"Id":"` + imgWeb + `"}`))
	h.f.tags["example/web:1"] = imgWeb
	h.f.AddVolume(dockerfake.Volume("fw-app_own", "local", nil, map[string]string{LabelMigration: "mig-1"}))
	h.f.AddVolume(dockerfake.Volume("fw-app_full", "local", nil, nil))
	h.f.AddVolume(dockerfake.Volume("fw-app_empty", "local", nil, nil))
	h.f.AddVolume(dockerfake.Volume("fw-app_nfs", "local", map[string]string{"type": "nfs"}, nil))
	h.f.dist["example/local-app:1"] = fmt.Errorf("no such image: %w", cerrdefs.ErrNotFound)
	h.f.dist["registry.example.test/app:2"] = fmt.Errorf("registry down: %w", cerrdefs.ErrUnavailable)
	h.reply = func(s *svcSpec) (*HelperResult, error) {
		hr := &HelperResult{View: &HostView{NetOK: true, SysOK: true, Listeners: []Listener{{"tcp", "0.0.0.0", 443}},
			Local: []string{"192.0.2.10"}, Interfaces: []Iface{{Name: "lo"}, {Name: "eth0"}, {Name: "docker0", DevType: "bridge"}}},
			Paths: map[string]restore.PathInfo{
				"/srv/fw-app/new":  {Real: "/srv/fw-app/new", Empty: true},
				"/srv/fw-app/conf": {Real: "/srv/fw-app/conf", Exists: true, Dir: true},
				"/srv/fw-app/own":  {Real: "/srv/fw-app/own", Exists: true, Dir: true},
				"/srv/fw-app/file": {Real: "/srv/fw-app/file", Exists: true},
			},
			Statfs: map[string]FSInfo{"/var/lib/docker": {Dev: 7, Free: 1 << 30, OK: true}, "/srv/fw-app/new": {Dev: 7, Free: 1 << 30, OK: true}},
			Empty:  map[string]bool{}}
		for i, m := range s.mounts {
			if m.Source == "fw-app_empty" {
				hr.Empty[s.mounts[i].Target] = true
			}
			if m.Source == "fw-app_full" {
				hr.Empty[s.mounts[i].Target] = false
			}
		}
		return hr, nil
	}
	v := func(n string, opts map[string]string) *agentv1.RestoreVolumeCreateParams {
		return &agentv1.RestoreVolumeCreateParams{Name: n, DriverOpts: opts}
	}
	p := &agentv1.MigrationCheckParams{ProjectKey: "compose:fw-app", ContainerNames: []string{"fw-app-web-1", "fw-other-1"},
		Volumes:   []*agentv1.RestoreVolumeCreateParams{v("fw-app_own", nil), v("fw-app_full", nil), v("fw-app_empty", nil), v("fw-app_nfs", nil), v("fw-app_new", nil)},
		BindPaths: []string{"/srv/fw-app/new", "/srv/fw-app/conf", "/srv/fw-app/own", "/srv/fw-app/file", "/etc", "/srv/a:b", "/etc/localtime"},
		Ports: []*agentv1.PublishedPort{{HostPort: 443, Protocol: "tcp"}, {HostPort: 8080, Protocol: "tcp"},
			{HostPort: 8443, Protocol: "tcp"}},
		Networks: []*agentv1.MigrationNetworkCheck{{Spec: &agentv1.RestoreNetworkCreateParams{Name: "fw-lan", Driver: "macvlan",
			Options: map[string]string{"parent": "eth9"}, Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24"}}}, FixedIpv4: []string{"192.0.2.50"}}},
		ImageRefs: []string{"example/web:1", "example/local-app:1", "registry.example.test/app:2"},
		Space: []*agentv1.MigrationSpaceItem{{Kind: "volume", Name: "fw-app_new", Bytes: 100},
			{Kind: "bind", Name: "/srv/fw-app/new", Bytes: 10}, {Kind: "image", Name: "example/local-app:1", Bytes: 2000}},
		OwnMigrationIds: []string{"mig-1"}, OwnPaths: []string{"/srv/fw-app/own"}}
	res, rej := h.do(&agentv1.Operation{Type: TypeCheck, TypedParams: &agentv1.Operation_MigrationCheck{MigrationCheck: p}})
	if rej != nil {
		t.Fatalf("rejected %v", rej)
	}
	r := res.GetMigrationCheck()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !r.GetHostView() || r.GetPlatform() != "linux/amd64" {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	names := map[string]agentv1.MigrationNameStatus{}
	for _, n := range r.GetNames() {
		names[n.GetKind()+":"+n.GetName()] = n.GetStatus()
	}
	wantNames := map[string]agentv1.MigrationNameStatus{
		"project:fw-app":         agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE,
		"container:fw-app-web-1": agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE,
		"container:fw-other-1":   agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_TAKEN,
		"volume:fw-app_own":      agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_OWN,
		"volume:fw-app_full":     agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_NOT_EMPTY,
		"volume:fw-app_empty":    agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_EMPTY,
		"volume:fw-app_nfs":      agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_DIFFERS,
		"volume:fw-app_new":      agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE,
	}
	for k, want := range wantNames {
		if names[k] != want {
			t.Errorf("%s: got %v want %v", k, names[k], want)
		}
	}
	paths := map[string]agentv1.MigrationPathStatus{}
	for _, p := range r.GetPaths() {
		paths[p.GetPath()] = p.GetStatus()
	}
	wantPaths := map[string]agentv1.MigrationPathStatus{
		"/srv/fw-app/new":  agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_ABSENT,
		"/srv/fw-app/conf": agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_NON_EMPTY,
		"/srv/fw-app/own":  agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_OWN,
		"/srv/fw-app/file": agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_FILE,
		"/etc":             agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_UNSUPPORTED, // protected, not on the system list
		"/srv/a:b":         agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_UNSUPPORTED,
		"/etc/localtime":   agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_SYSTEM,
	}
	for k, want := range wantPaths {
		if paths[k] != want {
			t.Errorf("%s: got %v want %v", k, paths[k], want)
		}
	}
	ports := r.GetPorts()
	if ports[0].GetHolder() != agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_LISTENER ||
		ports[1].GetHolder() != agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RUNNING ||
		ports[2].GetHolder() != agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NONE {
		t.Fatalf("ports %v", ports)
	}
	if n := r.GetNetworks()[0]; n.GetParentStatus() != agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_MISSING ||
		n.GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_ABSENT {
		t.Fatalf("network %v", n)
	}
	if !slices.Equal(r.GetInterfaces(), []string{"eth0"}) {
		t.Fatalf("interfaces %v", r.GetInterfaces())
	}
	av := map[string]*agentv1.MigrationImageState{}
	for _, i := range r.GetImages() {
		av[i.GetReference()] = i
	}
	if w := av["example/web:1"]; w.GetAvailability() != agentv1.MigrationImageAvailability_MIGRATION_IMAGE_AVAILABILITY_PULLABLE ||
		!w.GetPresent() || !slices.Equal(w.GetUsedBy(), []string{"fw-other-1"}) || w.GetRegistryDigest() == "" {
		t.Fatalf("web %v", w)
	}
	if av["example/local-app:1"].GetAvailability() != agentv1.MigrationImageAvailability_MIGRATION_IMAGE_AVAILABILITY_NOT_PULLABLE ||
		av["registry.example.test/app:2"].GetAvailability() != agentv1.MigrationImageAvailability_MIGRATION_IMAGE_AVAILABILITY_REGISTRY_UNREACHABLE {
		t.Fatalf("images %v", r.GetImages())
	}
	fs := r.GetFilesystems()
	if len(fs) != 1 || fs[0].GetNeedBytes() != 2110 || !fs[0].GetMeasured() {
		t.Fatalf("filesystems %v", fs)
	}
	// The probe got no volume that is free, own or of another driver, and no refused path.
	s := h.probes[0]
	var srcs []string
	for _, m := range s.mounts {
		srcs = append(srcs, m.Source)
	}
	if !slices.Equal(srcs, []string{"/", "fw-app_full", "fw-app_empty"}) || slices.Contains(s.req.Paths, "/etc") || s.network != "" {
		t.Fatalf("probe mounts %v paths %v", srcs, s.req.Paths)
	}

	// A probe that cannot run at all.
	h.reply = func(*svcSpec) (*HelperResult, error) {
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "create")
	}
	res, _ = h.do(&agentv1.Operation{Type: TypeCheck, TypedParams: &agentv1.Operation_MigrationCheck{MigrationCheck: p}})
	if res.GetMigrationCheck().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_HOST_VIEW {
		t.Fatalf("got %s", mustJSON(t, res))
	}
}

func TestValidation(t *testing.T) {
	h := newHarness(t)
	repo := &agentv1.RestoreRepository{Url: "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/",
		Password: "test-only-pw"}
	sha := strings.Repeat("f", 64)
	bad := []*agentv1.Operation{
		{Type: TypeSourceCheck},
		{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{
			StackKey: "compose:fw-app", Binds: []string{"relative/path"}}}},
		{Type: TypeCheck, TypedParams: &agentv1.Operation_MigrationCheck{MigrationCheck: &agentv1.MigrationCheckParams{
			ProjectKey: "compose:fw-app", BindPaths: []string{"/srv/../etc"}}}},
		{Type: TypeCheck, TypedParams: &agentv1.Operation_MigrationCheck{MigrationCheck: &agentv1.MigrationCheckParams{
			ProjectKey: "compose:fw-app", ImageRefs: []string{"bad ref!"}}}},
		{Type: TypeAddressProbe, TypedParams: &agentv1.Operation_NetworkAddressProbe{NetworkAddressProbe: &agentv1.NetworkAddressProbeParams{
			Network: "fw-lan", Ipv4: slices.Repeat([]string{"192.0.2.5"}, 65)}}},
		{Type: TypeAddressProbe, TypedParams: &agentv1.Operation_NetworkAddressProbe{NetworkAddressProbe: &agentv1.NetworkAddressProbeParams{
			Network: "fw-lan", Ipv4: []string{"2001:db8::5"}}}},
		{Type: TypeAddressProbe, TypedParams: &agentv1.Operation_NetworkAddressProbe{NetworkAddressProbe: &agentv1.NetworkAddressProbeParams{
			Network: "host", Ipv4: []string{"192.0.2.5"}}}},
		{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
			StackKey: "compose:fw-app", StackId: "0193b8a0-0000-7000-8000-00000000000c", Repository: repo, References: []string{"example/web:1"},
			Platform: "linux"}}},
		{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
			StackKey: "compose:fw-app", StackId: "0193b8a0-0000-7000-8000-00000000000c",
			Repository: &agentv1.RestoreRepository{Url: "rest:https://central.example.test/elsewhere/", Password: "x"},
			References: []string{"example/web:1"}, Platform: "linux/amd64"}}},
		{Type: TypeImageImport, TypedParams: &agentv1.Operation_ImageImport{ImageImport: &agentv1.ImageImportParams{
			Repository: repo, Platform: "linux/amd64", Images: []*agentv1.ImageImportItem{{SnapshotId: "latest",
				SourceImageId: imgWeb, References: []string{"example/web:1"}, TarBytes: 10, Sha256: sha}}}}},
		{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
			StackKey: "compose:fw-app"}}},
		{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
			Volumes: []string{"fw-app_data"}}}},
		{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
			HoldOperationId: "op-stop", Volumes: []string{"fw-app_data"}, MigrationId: "mig-1"}}},
	}
	for i, op := range bad {
		if _, rej := h.do(op); rej.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
			t.Errorf("case %d: %v", i, rej)
		}
	}
}

func TestAddressProbe(t *testing.T) {
	h := newHarness(t)
	h.f.AddNetwork(dockerfake.Network("net-m", "fw-lan", "macvlan", nil, map[string]string{"parent": "eth0"}, nil))
	h.f.AddNetwork(dockerfake.Network("net-3", "fw-l3", "ipvlan", nil, map[string]string{"parent": "eth0", "ipvlan_mode": "l3"}, nil))
	probe := func(net string, ips ...string) *agentv1.OperationResult {
		res, rej := h.do(&agentv1.Operation{Type: TypeAddressProbe, TypedParams: &agentv1.Operation_NetworkAddressProbe{
			NetworkAddressProbe: &agentv1.NetworkAddressProbeParams{Network: net, Ipv4: ips}}})
		if rej != nil {
			t.Fatalf("rejected %v", rej)
		}
		return res
	}
	h.reply = func(s *svcSpec) (*HelperResult, error) {
		return &HelperResult{Answers: []Answer{{IPv4: "192.0.2.50", Answered: true, MAC: "02:00:00:00:00:01"}, {IPv4: "192.0.2.51"}}}, nil
	}
	res := probe("fw-lan", "192.0.2.50", "192.0.2.51")
	a := res.GetNetworkAddressProbe().GetAnswers()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(a) != 2 || !a[0].GetAnswered() || a[1].GetAnswered() {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	if s := h.probes[0]; s.network != "fw-lan" || !slices.Equal(s.caps, []string{"NET_RAW"}) || len(s.mounts) != 0 || s.req.Action != ActionARP {
		t.Fatalf("probe %+v", s)
	}
	if r := probe("fw-l3", "192.0.2.50"); r.GetNetworkAddressProbe().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_PROBEABLE {
		t.Fatalf("l3 %s", mustJSON(t, r))
	}
	if r := probe("fw-gone", "192.0.2.50"); r.GetNetworkAddressProbe().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NETWORK_MISSING ||
		r.GetDetail() != "network_missing: fw-gone" {
		t.Fatalf("missing %s", mustJSON(t, r))
	}
}

func TestStackRemoveLeftovers(t *testing.T) {
	h := newHarness(t)
	h.f.AddVolume(dockerfake.Volume("fw-app_data", "local", nil, map[string]string{LabelMigration: "mig-1"}))
	h.f.AddVolume(dockerfake.Volume("fw-app_used", "local", nil, map[string]string{LabelMigration: "mig-1"}))
	h.f.AddVolume(dockerfake.Volume("fw-other_data", "local", nil, nil))
	user := dockerfake.Container{ID: dockerfake.ID("usr"), Name: "fw-user-1", Image: imgWeb, ImageRef: "example/web:1",
		Status: "exited", Mounts: []dockerfake.Mount{{Type: "volume", Name: "fw-app_used", Destination: "/d"}}}
	h.f.AddContainer(user.JSON())
	h.f.AddNetwork([]byte(`{"Id":"net-free","Name":"fw-lan","Driver":"macvlan","Containers":{}}`))
	h.f.AddNetwork([]byte(`{"Id":"net-user","Name":"fw-user","Driver":"bridge","Containers":{}}`)) // not made by Ferryway
	h.created("net-free", "net-busy")
	h.f.AddNetwork(dockerfake.Network("net-busy", "fw-busy", "bridge", nil, nil, nil))
	res, rej := h.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		Volumes: []string{"fw-app_data", "fw-app_used", "fw-other_data", "fw-app_gone"}, Networks: []string{"fw-lan", "fw-busy", "fw-user", "bridge"},
		MigrationId: "mig-1"}}})
	if rej != nil {
		t.Fatalf("rejected %v", rej)
	}
	got := map[string]string{}
	for _, o := range res.GetStackRemove().GetObjects() {
		got[o.GetKind()+":"+o.GetName()] = strings.TrimPrefix(o.GetState().String(), "REMOVED_STATE_") + "/" + o.GetReason()
	}
	want := map[string]string{
		"volume:fw-app_data": "REMOVED/", "volume:fw-app_used": "KEPT/in_use_outside", "volume:fw-other_data": "KEPT/not_labelled",
		"volume:fw-app_gone": "ALREADY_GONE/", "network:fw-lan": "REMOVED/", "network:fw-busy": "KEPT/attached",
		"network:bridge": "KEPT/outside_stack", "network:fw-user": "KEPT/outside_stack",
	}
	for k, w := range want {
		if got[k] != w {
			t.Errorf("%s: got %q want %q", k, got[k], w)
		}
	}
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || res.GetStackRemove().GetHoldReleased() {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	h.f.mu.Lock()
	calls := slices.Clone(h.f.calls)
	h.f.mu.Unlock()
	if !slices.Equal(calls, []string{"rm volume fw-app_data", "rm network net-free"}) {
		t.Fatalf("calls %v", calls)
	}
	// With a key but no hold: nothing is removed.
	res, _ = h.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		StackKey: "compose:fw-app", HoldOperationId: "op-stop", Volumes: []string{"fw-app_data"}}}})
	if res.GetStackRemove().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_HOLD_MISSING || len(res.GetStackRemove().GetObjects()) != 0 {
		t.Fatalf("got %s", mustJSON(t, res))
	}
}

func TestExportRefusals(t *testing.T) {
	h := newHarness(t)
	addSourceStack(h.f)
	delete(h.f.tags, "example/local-app:1")
	repo := &agentv1.RestoreRepository{Url: "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/",
		Password: "test-only-pw"}
	export := func(refs ...string) *agentv1.OperationResult {
		res, rej := h.do(&agentv1.Operation{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
			StackKey: "compose:fw-app", StackId: "0193b8a0-0000-7000-8000-00000000000c", Repository: repo, References: refs, Platform: "linux/amd64"}}})
		if rej != nil {
			t.Fatalf("rejected %v", rej)
		}
		return res
	}
	if r := export("example/other:1"); r.GetImageExport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_IN_STACK {
		t.Fatalf("got %s", mustJSON(t, r))
	}
	// The job's container runs imgWeb2 but "example/local-app:1" is not even on the node here.
	r := export("example/local-app:1")
	if r.GetImageExport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_MISSING ||
		r.GetImageExport().GetImages()[0].GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_MISSING {
		t.Fatalf("got %s", mustJSON(t, r))
	}
	if strings.Contains(mustJSON(t, r), "test-only-pw") {
		t.Fatal("password in a result")
	}
	// Pinned by digest: refused before anything is copied (no service container runs here).
	pinned := "example/pinned@sha256:" + strings.Repeat("e", 64)
	h.f.AddContainer(dockerfake.Container{ID: dockerfake.ID("pin"), Name: "fw-app-pin-1", Image: imgWeb, ImageRef: pinned,
		Labels: map[string]string{inventory.LabelProject: "fw-app", inventory.LabelService: "pin"}}.JSON())
	h.f.tags[pinned] = imgWeb
	r = export(pinned)
	if r.GetImageExport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_BY_DIGEST ||
		r.GetImageExport().GetImages()[0].GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_BY_DIGEST || r.GetDetail() != "by_digest: "+pinned {
		t.Fatalf("got %s", mustJSON(t, r))
	}
}

// saveStream is the Engine's image stream: data, then err (nil: a complete stream).
type saveStream struct {
	io.Reader
	err error
}

func (s *saveStream) Read(p []byte) (int, error) {
	n, err := s.Reader.Read(p)
	if errors.Is(err, io.EOF) && s.err != nil {
		err = s.err
	}
	return n, err
}
func (s *saveStream) Close() error { return nil }

// The export's failure names the side that failed, restic's own message is in the agent's log,
// and restic has the room for its packs that a backup has: with a repository slower than the
// Engine, 64 MB were full after a few packs and every export ended with "no space left".
func TestExportResticFailure(t *testing.T) {
	const ref = "example/web:1"
	run := func(streamErr error, reply func(s *svcSpec) *HelperResult) (*harness, *agentv1.OperationResult, string) {
		h := newHarness(t)
		addSourceStack(h.f)
		h.f.save = func() io.ReadCloser { return &saveStream{Reader: strings.NewReader("image tar"), err: streamErr} }
		h.reply = func(s *svcSpec) (*HelperResult, error) { return reply(s), nil }
		var logs strings.Builder
		h.o.Log = slog.New(slog.NewTextHandler(&logs, nil))
		op := &agentv1.Operation{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
			StackKey: "compose:fw-app", StackId: "0193b8a0-0000-7000-8000-00000000000c", References: []string{ref}, Platform: "linux/amd64",
			Repository: &agentv1.RestoreRepository{Url: "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/",
				Password: "test-only-pw"}}}}
		res, rej := h.do(op)
		if rej != nil {
			t.Fatal(rej)
		}
		return h, res, logs.String()
	}
	// restic fails without reading its input: the export's pipe breaks too, but restic is the cause.
	const msg = "Fatal: unable to save snapshot: write /tmp/restic-temp-pack-1: no space left on device"
	h, res, logs := run(nil, func(*svcSpec) *HelperResult {
		return &HelperResult{Error: HErrRestic, What: "restic_exit_1", ExitCode: 1, ResticErrors: []string{msg}}
	})
	if res.GetImageExport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_RESTIC || res.GetDetail() != "restic: restic_exit_1" {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	if !strings.Contains(logs, "no space left on device") || !strings.Contains(logs, res.GetOperationId()) {
		t.Fatalf("restic's message is not in the log: %q", logs)
	}
	opts, err := h.o.createOptions(nil, &svcSpec{opID: "op-1", req: h.probes[0].req})
	if err != nil || !strings.Contains(opts.HostConfig.Tmpfs["/tmp"], "size=1g") {
		t.Fatalf("export tmpfs %v %v", opts.HostConfig, err)
	}
	if opts, _ = h.o.createOptions(nil, &svcSpec{opID: "op-1", req: &Request{Action: ActionScan}}); !strings.Contains(opts.HostConfig.Tmpfs["/tmp"], "size=64m") {
		t.Fatalf("scan tmpfs %v", opts.HostConfig.Tmpfs)
	}
	// The Engine's stream breaks: the helper gets the trailer that says so.
	_, res, _ = run(errors.New("test: engine stream"), func(s *svcSpec) *HelperResult {
		if _, err := unframe(s.stdin, io.Discard); !errors.Is(err, errRelay) {
			t.Errorf("relay accepted a failed stream: %v", err)
		}
		return &HelperResult{Error: HErrStream, What: "restic_exit_1", ExitCode: 1}
	})
	if res.GetImageExport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_STREAM {
		t.Fatalf("got %s", mustJSON(t, res))
	}
	_, res, _ = run(nil, func(s *svcSpec) *HelperResult {
		if _, err := unframe(s.stdin, io.Discard); err != nil {
			t.Error(err)
		}
		return &HelperResult{Snapshot: strings.Repeat("5", 64)}
	})
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || res.GetImageExport().GetImages()[0].GetTarBytes() != 9 {
		t.Fatalf("got %s", mustJSON(t, res))
	}
}

// Pass 1 of an import: every reference asked must be in the tar, and no other. A tar without one
// of them would be loaded and leave an untagged image.
func TestImportNamesMustMatch(t *testing.T) {
	const ref = "example/local-app:1"
	for _, c := range []struct {
		names []string
		want  agentv1.MigrationFailure
	}{
		{nil, agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CORRUPT},
		{[]string{ref, "ferryway/agent:latest"}, agentv1.MigrationFailure_MIGRATION_FAILURE_UNEXPECTED_TAG},
	} {
		h := newHarness(t)
		h.reply = func(*svcSpec) (*HelperResult, error) {
			return &HelperResult{Bytes: 5, SHA256: strings.Repeat("0", 64), Names: c.names}, nil
		}
		res, rej := h.do(&agentv1.Operation{Type: TypeImageImport, TypedParams: &agentv1.Operation_ImageImport{ImageImport: &agentv1.ImageImportParams{
			Repository: &agentv1.RestoreRepository{Password: "test-only-pw",
				Url: "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/"},
			Platform: "linux/amd64", Images: []*agentv1.ImageImportItem{{SnapshotId: strings.Repeat("5", 64), SourceImageId: imgWeb,
				References: []string{ref}, TarBytes: 5, Sha256: strings.Repeat("0", 64)}}}}})
		if rej != nil || res.GetImageImport().GetFailure() != c.want {
			t.Errorf("%v: got %v %v", c.names, res, rej)
		}
		if len(h.probes) != 1 {
			t.Errorf("%v: pass 2 ran", c.names)
		}
	}
}

func TestFinishAndInterrupted(t *testing.T) {
	res := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackRemove{StackRemove: &agentv1.StackRemoveResult{}}}
	finish(res, errors.New("Error response from daemon: secret engine text"))
	if res.GetDetail() != "docker: error" || res.GetStackRemove().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_DOCKER {
		t.Fatalf("got %v", res)
	}
	res = &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_ImageImport{ImageImport: &agentv1.ImageImportResult{}}}
	finish(res, context.DeadlineExceeded)
	if res.GetImageImport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_TIMED_OUT {
		t.Fatalf("got %v", res)
	}
	for _, name := range Types() {
		if !h(t).r.Handles(name) {
			t.Errorf("%s not registered", name)
		}
	}
	got := h(t).r.Types()
	for _, name := range Types() {
		if !slices.Contains(got, name) {
			t.Errorf("%s not announced", name)
		}
	}
}

// noEngine is the backup executor's Engine where nothing may ask it.
type noEngine struct{ backup.Engine }

// A network's labels and options may hold a credential. The result of migration.source.check
// brings them to the central; once that has it, the journal, kept for days, has them no more
// (e2e of 24 Dec: the label's value in the agent's state volume).
func TestSourceCheckValuesLeaveTheJournal(t *testing.T) {
	h := newHarness(t)
	j, err := backup.OpenJournal(t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	h.r.Journal = j
	addSourceStack(h.f)
	h.reply = func(s *svcSpec) (*HelperResult, error) { return &HelperResult{}, nil }
	res, rej := h.do(&agentv1.Operation{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{
		MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{StackKey: "compose:fw-app"}}})
	if rej != nil {
		t.Fatalf("rejected %v", rej)
	}
	id := res.GetOperationId()
	stored := func() []*agentv1.MigrationNetwork {
		en, err := j.Load(id)
		if err != nil {
			t.Fatal(err)
		}
		r, err := en.LoadResult()
		if err != nil || r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("stored result %v %v", r, err)
		}
		return r.GetMigrationSourceCheck().GetNetworks()
	}
	values := func(nets []*agentv1.MigrationNetwork) (n int) {
		for _, net := range nets {
			n += len(net.GetSpec().GetLabels()) + len(net.GetSpec().GetOptions())
		}
		return n
	}
	// Not acknowledged: sent again whole when the connection comes back.
	if before := stored(); len(before) != 2 || values(before) == 0 {
		t.Fatalf("before the acknowledgement %v", before)
	}
	// As the channel does: every acknowledgement goes to the backup executor first, which shares
	// the journal and has nothing to do with this entry.
	(&backup.Executor{Engine: noEngine{}, Journal: j, Log: slog.New(slog.DiscardHandler)}).AckResult(id)
	h.r.AckResult(id)
	if after := stored(); len(after) != 2 || values(after) != 0 || after[1].GetSpec().GetName() == "" {
		t.Fatalf("labels or options still in the journal: %v", after)
	}
}

func h(t *testing.T) *harness { return newHarness(t) }

// The journal path of the phase 2 types (P26): the entry written before the run with the
// plan and the result, resent in Resync as restore_result until acknowledged; an operation
// the agent did not finish gets a failed, typed result at the next start.
func TestJournalPath(t *testing.T) {
	h := newHarness(t)
	j, err := backup.OpenJournal(t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	h.r.Journal = j
	h.f.AddVolume(dockerfake.Volume("fw-app_data", "local", nil, map[string]string{LabelMigration: "mig-1"}))
	res, rej := h.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		Volumes: []string{"fw-app_data"}, MigrationId: "mig-1"}}})
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("got %v %v", res, rej)
	}
	id := res.GetOperationId()
	en, err := j.Load(id)
	if err != nil || en.Kind != TypeStackRemove || !strings.Contains(string(en.Plan), "fw-app_data") || en.Result == nil {
		t.Fatalf("entry %+v %v", en, err)
	}
	find := func(id string) *agentv1.JournalEntry {
		for _, je := range h.r.ResyncEntries(nil) {
			if je.GetOperationId() == id {
				return je
			}
		}
		return nil
	}
	je := find(id)
	if je.GetType() != TypeStackRemove || je.GetRestoreResult().GetStackRemove().GetObjects()[0].GetName() != "fw-app_data" {
		t.Fatalf("resync %v", je)
	}
	h.r.AckResult(id)
	if find(id) != nil {
		t.Fatal("acknowledged result still in resync")
	}

	// An import the agent did not finish.
	if err := j.Create(&backup.Entry{OperationID: "op-interrupted", Kind: TypeImageImport, State: "running"}); err != nil {
		t.Fatal(err)
	}
	if _, err := h.r.RecoverAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	je = find("op-interrupted")
	r := je.GetRestoreResult()
	if je.GetState() != "finished" || r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
		r.GetImageImport() == nil || r.GetImageImport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_CANCELLED {
		t.Fatalf("interrupted %v", je)
	}
	// The executed id stays refused.
	op := &agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		Volumes: []string{"fw-app_data"}, MigrationId: "mig-1"}}}
	op.OperationId, op.DeadlineUnixMs = id, time.Now().Add(time.Minute).UnixMilli()
	var again *agentv1.OperationRejected
	h.r.Handle(context.Background(), op, func(f *agentv1.Frame) error { again = f.GetOperationRejected(); return nil })
	if again.GetReason() != agentv1.RejectReason_REJECT_REASON_DUPLICATE {
		t.Fatalf("repeat id %v", again)
	}
}
