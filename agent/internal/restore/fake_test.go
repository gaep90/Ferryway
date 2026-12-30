package restore

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"iter"
	"strings"
	"sync"
	"testing"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/jsonstream"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

// fakeEngine adds the write calls of the restore operations to dockerfake.Engine.
// Only invented values are used (names "wa10-…", RFC 5737 addresses).
type fakeEngine struct {
	*dockerfake.Engine

	mu       sync.Mutex
	volumes  []client.VolumeCreateOptions
	networks map[string]client.NetworkCreateOptions
	updates  map[string]container.RestartPolicy // by container ID
	created  []client.ContainerCreateOptions
	started  []string
	status   map[string]string // container name -> status override
	health   map[string]string // container name -> health override
	present  map[string]bool   // image references on the node
	imageIDs map[string]string // image reference -> local image ID ("" when not set)
	pullErr  map[string]error
	distErr  map[string]error
	pulled   []string
	removed  []string
	volErr   map[string]error // VolumeRemove, by name prefix
	volGone  []string         // volumes removed, in order
	startErr map[string]error
	stopErr  map[string]error // by container name
	stopped  []string         // container names, in order
	// onStop runs before a container is stopped (outside the lock), by container name.
	onStop func(name string)
	// startedHealth is the health given to a started container ("" = no healthcheck).
	startedHealth map[string]string
	// startedExit makes a started container exit at once with that code (run-once).
	startedExit map[string]int
	exitCode    map[string]int
}

func newFake() *fakeEngine {
	return &fakeEngine{Engine: dockerfake.New(), networks: map[string]client.NetworkCreateOptions{},
		updates: map[string]container.RestartPolicy{}, status: map[string]string{}, health: map[string]string{},
		present: map[string]bool{}, imageIDs: map[string]string{}, pullErr: map[string]error{}, distErr: map[string]error{}, startedHealth: map[string]string{},
		startedExit: map[string]int{}, exitCode: map[string]int{},
		startErr: map[string]error{}, stopErr: map[string]error{}}
}

func (f *fakeEngine) ContainerInspect(ctx context.Context, id string, o client.ContainerInspectOptions) (client.ContainerInspectResult, error) {
	r, err := f.Engine.ContainerInspect(ctx, id, o)
	if err != nil {
		return r, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	name := strings.TrimPrefix(r.Container.Name, "/")
	if s, ok := f.status[name]; ok {
		r.Container.State.Status = container.ContainerState(s)
		r.Container.State.Running = s == "running"
		r.Container.State.ExitCode = f.exitCode[name]
	}
	if h, ok := f.health[name]; ok {
		if h == "" {
			r.Container.State.Health = nil
		} else {
			r.Container.State.Health = &container.Health{Status: container.HealthStatus(h)}
		}
	}
	if p, ok := f.updates[r.Container.ID]; ok {
		r.Container.HostConfig.RestartPolicy = p
	}
	return r, nil
}

func (f *fakeEngine) VolumeCreate(_ context.Context, o client.VolumeCreateOptions) (client.VolumeCreateResult, error) {
	f.mu.Lock()
	f.volumes = append(f.volumes, o)
	f.mu.Unlock()
	driver := o.Driver
	if driver == "" {
		driver = "local"
	}
	f.AddVolume(dockerfake.Volume(o.Name, driver, o.DriverOpts, o.Labels))
	r, err := f.VolumeInspect(context.Background(), o.Name, client.VolumeInspectOptions{})
	return client.VolumeCreateResult{Volume: r.Volume}, err
}

func (f *fakeEngine) VolumeRemove(_ context.Context, name string, _ client.VolumeRemoveOptions) (client.VolumeRemoveResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for p, err := range f.volErr {
		if strings.HasPrefix(name, p) {
			return client.VolumeRemoveResult{}, err
		}
	}
	f.volGone = append(f.volGone, name)
	f.Remove(name)
	return client.VolumeRemoveResult{}, nil
}

func (f *fakeEngine) NetworkCreate(_ context.Context, name string, o client.NetworkCreateOptions) (client.NetworkCreateResult, error) {
	f.mu.Lock()
	f.networks[name] = o
	f.mu.Unlock()
	var ipam []map[string]string
	if o.IPAM != nil {
		for _, c := range o.IPAM.Config {
			m := map[string]string{"Subnet": c.Subnet.String()}
			if c.Gateway.IsValid() {
				m["Gateway"] = c.Gateway.String()
			}
			ipam = append(ipam, m)
		}
	}
	f.AddNetwork(dockerfake.Network("net-"+name, name, o.Driver, o.Labels, o.Options, ipam))
	return client.NetworkCreateResult{ID: "net-" + name}, nil
}

func (f *fakeEngine) ContainerUpdate(ctx context.Context, id string, o client.ContainerUpdateOptions) (client.ContainerUpdateResult, error) {
	r, err := f.Engine.ContainerInspect(ctx, id, client.ContainerInspectOptions{})
	if err != nil {
		return client.ContainerUpdateResult{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.updates[r.Container.ID] = *o.RestartPolicy
	return client.ContainerUpdateResult{}, nil
}

func (f *fakeEngine) ContainerCreate(_ context.Context, o client.ContainerCreateOptions) (client.ContainerCreateResult, error) {
	f.mu.Lock()
	f.created = append(f.created, o)
	f.status[o.Name] = "created"
	f.mu.Unlock()
	id := dockerfake.ID(o.Name)
	c := dockerfake.Container{ID: id, Name: o.Name, Image: "sha256:" + strings.Repeat("ab", 32), ImageRef: o.Config.Image,
		Labels: o.Config.Labels, Status: "created", NetworkMode: string(o.HostConfig.NetworkMode),
		Restart: string(o.HostConfig.RestartPolicy.Name)}
	f.AddContainer(c.JSON())
	return client.ContainerCreateResult{ID: id}, nil
}

func (f *fakeEngine) ContainerStart(ctx context.Context, id string, _ client.ContainerStartOptions) (client.ContainerStartResult, error) {
	if r, err := f.Engine.ContainerInspect(ctx, id, client.ContainerInspectOptions{}); err == nil {
		id = strings.TrimPrefix(r.Container.Name, "/") // state overrides are kept by name
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.startErr[id]; err != nil {
		return client.ContainerStartResult{}, err
	}
	f.started = append(f.started, id)
	f.status[id] = "running"
	if code, ok := f.startedExit[id]; ok {
		f.status[id], f.exitCode[id] = "exited", code
	}
	if h, ok := f.startedHealth[id]; ok {
		f.health[id] = h
	}
	return client.ContainerStartResult{}, nil
}

func (f *fakeEngine) ContainerStop(ctx context.Context, id string, _ client.ContainerStopOptions) (client.ContainerStopResult, error) {
	r, err := f.Engine.ContainerInspect(ctx, id, client.ContainerInspectOptions{})
	if err != nil {
		return client.ContainerStopResult{}, err
	}
	name := strings.TrimPrefix(r.Container.Name, "/")
	if f.onStop != nil {
		f.onStop(name)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.stopErr[name]; err != nil {
		return client.ContainerStopResult{}, err
	}
	f.stopped = append(f.stopped, name)
	f.status[name] = "exited"
	return client.ContainerStopResult{}, nil
}

func (f *fakeEngine) ContainerAttach(context.Context, string, client.ContainerAttachOptions) (client.ContainerAttachResult, error) {
	return client.ContainerAttachResult{}, errors.New("not used: the helper is replaced in unit tests")
}

func (f *fakeEngine) ContainerWait(context.Context, string, client.ContainerWaitOptions) client.ContainerWaitResult {
	return client.ContainerWaitResult{}
}

func (f *fakeEngine) ContainerKill(context.Context, string, client.ContainerKillOptions) (client.ContainerKillResult, error) {
	return client.ContainerKillResult{}, nil
}

func (f *fakeEngine) ContainerRemove(_ context.Context, id string, _ client.ContainerRemoveOptions) (client.ContainerRemoveResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.removed = append(f.removed, id)
	return client.ContainerRemoveResult{}, nil
}

func (f *fakeEngine) ImageInspect(ctx context.Context, id string, o ...client.ImageInspectOption) (client.ImageInspectResult, error) {
	f.mu.Lock()
	ok, imageID := f.present[id], f.imageIDs[id]
	f.mu.Unlock()
	if ok {
		var r client.ImageInspectResult
		r.ID = imageID
		return r, nil
	}
	return f.Engine.ImageInspect(ctx, id, o...)
}

type pullResp struct{ io.ReadCloser }

func (pullResp) JSONMessages(context.Context) iter.Seq2[jsonstream.Message, error] {
	return func(func(jsonstream.Message, error) bool) {}
}
func (pullResp) Wait(context.Context) error { return nil }

func (f *fakeEngine) ImagePull(_ context.Context, ref string, _ client.ImagePullOptions) (client.ImagePullResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.pullErr[ref]; err != nil {
		return nil, err
	}
	f.pulled = append(f.pulled, ref)
	f.present[ref] = true
	return pullResp{io.NopCloser(strings.NewReader(""))}, nil
}

func (f *fakeEngine) DistributionInspect(_ context.Context, ref string, _ client.DistributionInspectOptions) (client.DistributionInspectResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return client.DistributionInspectResult{}, f.distErr[ref]
}

func notFoundErr(what string) error { return fmt.Errorf("%s: %w", what, cerrdefs.ErrNotFound) }

// ---------------------------------------------------------------- fixtures

const ownHost = "a9e7c0de0001"

// agentContainer is the agent itself: on network wa10-net, with the socket mounted.
func agentContainer() dockerfake.Container {
	return dockerfake.Container{ID: ownHost + strings.Repeat("0", 52), Name: "wa10-agent", Image: "sha256:" + strings.Repeat("cd", 32),
		ImageRef: "ferryway-agent:dev", Labels: map[string]string{inventory.LabelFerryway: "agent"},
		NetworkMode: "wa10-net", Networks: map[string][]string{"wa10-net": nil, "wa10-extra": nil},
		Mounts: []dockerfake.Mount{{Type: "bind", Source: "/run/docker.sock", Destination: dockerSocket, RW: true}}}
}

// composeContainer is a container of Compose project p.
func composeContainer(p, service, status string, mounts ...dockerfake.Mount) dockerfake.Container {
	name := p + "-" + service + "-1"
	return dockerfake.Container{ID: dockerfake.ID(name), Name: name, Image: "sha256:" + strings.Repeat("ef", 32),
		ImageRef: "busybox:1.37", Status: status, Mounts: mounts, Restart: "unless-stopped",
		Labels: map[string]string{inventory.LabelProject: p, inventory.LabelService: service,
			inventory.LabelWorkingDir: "/srv/" + p, inventory.LabelConfigFiles: "/srv/" + p + "/compose.yaml"}}
}

type harness struct {
	t      *testing.T
	f      *fakeEngine
	e      *Executor
	frames []*agentv1.Frame
	reqs   []*svcSpec
	// answer returns the helper's result for a spec.
	answer func(s *svcSpec) (*HelperResult, error)
	fmu    sync.Mutex
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	f := newFake()
	f.AddContainer(agentContainer().JSON())
	ca := testpki.NewCA(t)
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, "node-example", time.Now().Add(-time.Hour), time.Now().Add(time.Hour))
	h := &harness{t: t, f: f}
	h.e = &Executor{
		API:     f,
		Scanner: &inventory.Scanner{API: f, Hostname: func() (string, error) { return ownHost, nil }},
		Identity: func() (*state.Identity, error) {
			return &state.Identity{NodeID: "node-example", Key: key, Cert: cert, CertPEM: testpki.CertPEM(cert), CA: ca.Cert}, nil
		},
		Poll:      time.Millisecond,
		Stability: time.Millisecond,
	}
	h.e.helper = func(_ context.Context, _ *inventory.Container, s *svcSpec) (*HelperResult, error) {
		h.fmu.Lock()
		h.reqs = append(h.reqs, s)
		h.fmu.Unlock()
		if h.answer != nil {
			return h.answer(s)
		}
		return defaultAnswer(s)
	}
	return h
}

// defaultAnswer is a helper that finds nothing to object to: every probed host path is
// an empty directory with no symlink, every mounted target empty, every source present,
// a Compose model with no refused setting; restores succeed.
func defaultAnswer(s *svcSpec) (*HelperResult, error) {
	switch s.req.Action {
	case ActionProbe:
		r := &HelperResult{Empty: map[string]bool{}, Paths: map[string]PathInfo{}}
		for _, p := range s.req.Probe {
			r.Empty[p] = true
		}
		for _, p := range s.req.Paths {
			r.Paths[p] = PathInfo{Real: p, Exists: true, Dir: true, Empty: true}
		}
		return r, nil
	case ActionComposeConfig:
		return &HelperResult{Config: &ComposeModel{}}, nil
	case ActionTest:
		return &HelperResult{Counts: &TreeCounts{RegularFiles: 12, RegularFileBytes: 300014, Dirs: 2, Symlinks: 1}}, nil
	case ActionRestore:
		return &HelperResult{WasEmpty: true, Summary: &RestoreSummary{TotalFiles: 12, FilesRestored: 12, FilesDeleted: 3,
			TotalBytes: 300014, BytesRestored: 300014}}, nil
	}
	return &HelperResult{}, nil
}

// actions lists the helper actions run so far.
func (h *harness) actions() []string {
	h.fmu.Lock()
	defer h.fmu.Unlock()
	var out []string
	for _, s := range h.reqs {
		out = append(out, s.req.Action)
	}
	return out
}

func (h *harness) send(f *agentv1.Frame) error {
	h.fmu.Lock()
	defer h.fmu.Unlock()
	h.frames = append(h.frames, f)
	return nil
}

// do runs one operation and returns its result (or rejection).
func (h *harness) do(op *agentv1.Operation) (*agentv1.OperationResult, *agentv1.OperationRejected) {
	h.t.Helper()
	if op.OperationId == "" {
		op.OperationId = fmt.Sprintf("op-%d", time.Now().UnixNano())
	}
	if op.DeadlineUnixMs == 0 {
		op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
	}
	h.fmu.Lock()
	from := len(h.frames)
	h.fmu.Unlock()
	h.e.Handle(context.Background(), op, h.send)
	h.fmu.Lock()
	defer h.fmu.Unlock()
	for _, f := range h.frames[from:] {
		if r := f.GetOperationResult(); r != nil && r.GetOperationId() == op.OperationId {
			return r, nil
		}
		if r := f.GetOperationRejected(); r != nil && r.GetOperationId() == op.OperationId {
			return nil, r
		}
	}
	h.t.Fatalf("no answer for %s", op.OperationId)
	return nil, nil
}

func repo() *agentv1.RestoreRepository {
	return &agentv1.RestoreRepository{
		Url:      "rest:https://central.example.test:8443/repo/0193b8a0-0000-7000-8000-000000000001/0193b8a0-0000-7000-8000-000000000002/",
		Password: "test-only-repository-password",
	}
}

var snap = strings.Repeat("5a", 32)

// bundleJSON builds a definition bundle around a Docker description.
func bundleJSON(t *testing.T, compose *BundleCompose, containers ...map[string]any) []byte {
	t.Helper()
	b, err := json.Marshal(map[string]any{"format": 1, "compose": compose, "portainer": nil,
		"docker": map[string]any{"containers": containers, "volumes": []any{}, "networks": []any{}}})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func descContainer(name, image string, labels map[string]string, hostConfig map[string]any, networks map[string]any) map[string]any {
	if hostConfig == nil {
		hostConfig = map[string]any{"NetworkMode": "bridge"}
	}
	c := map[string]any{"Name": name, "Image": "sha256:" + strings.Repeat("12", 32),
		"Config": map[string]any{"Image": image, "Labels": labels}, "HostConfig": hostConfig}
	if networks != nil {
		c["NetworkSettings"] = map[string]any{"Networks": networks}
	}
	return c
}
