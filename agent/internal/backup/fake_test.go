package backup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"sync"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Invented test values only.
const (
	testStackID  = "0190aaaa-0000-7000-8000-000000000001"
	testDestID   = "0190aaaa-0000-7000-8000-0000000000d1"
	testRepoID   = "0190aaaa-0000-7000-8000-0000000000e1"
	testPassword = "test-only-pw-7f3a9c"
	testNodeID   = "node-example"
	testVolume   = "wa6-demo-data"
	testBind     = "/srv/wa6-demo/conf"
	testBase     = "https://central.example.test:8443"
)

func testRepoURL() string { return testBase + "/repo/" + testDestID + "/" + testRepoID + "/" }

// fakeCtr is one container of the fake engine.
type fakeCtr struct {
	id, name, service string
	running           bool
	health            string // "" = no healthcheck; healthy after start otherwise
	unhealthyAlways   bool
	healthOutput      string // replaces "check failed" when set
	startedAt         time.Time
	dependsOn         string
	networkMode       string
	mounts            []container.MountPoint
	restartCount      int
}

type fakeService struct {
	id      string
	spec    ServiceSpec
	outR    *io.PipeReader
	outW    *io.PipeWriter
	errR    *io.PipeReader
	errW    *io.PipeWriter
	done    chan int
	signals chan string
	stopped chan struct{}
	once    sync.Once
	running bool
	removed bool
	code    int // exit code once ended
}

func (s *fakeService) ID() string        { return s.id }
func (s *fakeService) Stdout() io.Reader { return s.outR }
func (s *fakeService) Stderr() io.Reader { return s.errR }
func (s *fakeService) Done() <-chan int  { return s.done }

func (s *fakeService) out(lines ...string) {
	for _, l := range lines {
		_, _ = io.WriteString(s.outW, l+"\n")
	}
}
func (s *fakeService) errLine(lines ...string) {
	for _, l := range lines {
		_, _ = io.WriteString(s.errW, l+"\n")
	}
}

type fakeEngine struct {
	mu       sync.Mutex
	ctrs     map[string]*fakeCtr
	calls    []string
	services []*fakeService
	stopErr  map[string]error
	// stopLater: the stop request fails but the container stops shortly after.
	stopLater map[string]bool
	// inspectErrN and startErrN fail the next N calls for a container name.
	inspectErrN map[string]int
	startErrN   map[string]int
	// script drives each service container; it must end with exit().
	script func(e *fakeEngine, s *fakeService)
	runErr error
	// volumes overrides the kind of a volume (default: local).
	volumes map[string]VolumeInfo
	n       int
}

func (e *fakeEngine) exit(s *fakeService, code int) {
	s.once.Do(func() {
		_ = s.outW.Close()
		_ = s.errW.Close()
		e.mu.Lock()
		s.running = false
		s.code = code
		e.mu.Unlock()
		close(s.stopped)
		s.done <- code
	})
}

func (e *fakeEngine) call(c string) {
	e.mu.Lock()
	e.calls = append(e.calls, c)
	e.mu.Unlock()
}

func (e *fakeEngine) Calls() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	return slices.Clone(e.calls)
}

func (e *fakeEngine) find(id string) *fakeCtr {
	if c, ok := e.ctrs[id]; ok {
		return c
	}
	for _, c := range e.ctrs {
		if c.name == id {
			return c
		}
	}
	return nil
}

func (e *fakeEngine) Inspect(_ context.Context, id string) (ContainerStatus, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	c := e.find(id)
	if c == nil {
		return ContainerStatus{}, fmt.Errorf("no such container: %w", cerrdefs.ErrNotFound)
	}
	if e.inspectErrN[c.name] > 0 {
		e.inspectErrN[c.name]--
		return ContainerStatus{}, errors.New("transient inspect error")
	}
	st := ContainerStatus{ID: c.id, Name: c.name, Status: "exited", Running: c.running, StartedAt: c.startedAt, RestartCount: c.restartCount}
	if c.running {
		st.Status = "running"
		if c.health != "" {
			st.Health = "healthy"
			if c.unhealthyAlways {
				st.Health, st.LastHealthOutput = "unhealthy", "check failed"
				if c.healthOutput != "" {
					st.LastHealthOutput = c.healthOutput
				}
			}
		}
	}
	return st, nil
}

func (e *fakeEngine) Stop(_ context.Context, id string) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	c := e.find(id)
	e.calls = append(e.calls, "stop:"+c.name)
	if err := e.stopErr[c.name]; err != nil {
		if e.stopLater[c.name] {
			go func() {
				time.Sleep(50 * time.Millisecond)
				e.mu.Lock()
				c.running = false
				e.mu.Unlock()
			}()
		}
		return err
	}
	c.running = false
	return nil
}

func (e *fakeEngine) Start(_ context.Context, id string) error {
	e.mu.Lock()
	defer e.mu.Unlock()
	c := e.find(id)
	e.calls = append(e.calls, "start:"+c.name)
	if e.startErrN[c.name] > 0 {
		e.startErrN[c.name]--
		return errors.New("transient start error")
	}
	c.running = true
	c.startedAt = time.Now()
	return nil
}

func (e *fakeEngine) VolumeInfo(_ context.Context, name string) (VolumeInfo, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if vi, ok := e.volumes[name]; ok {
		return vi, nil
	}
	return VolumeInfo{Kind: agentv1.VolumeKind_VOLUME_KIND_LOCAL}, nil
}

func (e *fakeEngine) DockerRootDir(context.Context) (string, error) { return "/var/lib/docker", nil }

func (e *fakeEngine) RunService(_ context.Context, spec ServiceSpec) (Service, error) {
	if e.runErr != nil {
		return nil, e.runErr
	}
	s := &fakeService{spec: spec, done: make(chan int, 1), signals: make(chan string, 4), stopped: make(chan struct{}), running: true}
	s.outR, s.outW = io.Pipe()
	s.errR, s.errW = io.Pipe()
	e.mu.Lock()
	e.n++
	s.id = fmt.Sprintf("svc%d", e.n)
	e.services = append(e.services, s)
	e.calls = append(e.calls, "run:"+spec.Cmd[len(spec.Cmd)-1])
	e.mu.Unlock()
	go e.script(e, s)
	return s, nil
}

func (e *fakeEngine) ListServices(_ context.Context, prefix string) ([]ServiceRef, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	var out []ServiceRef
	for _, s := range e.services {
		if !s.removed && strings.HasPrefix(s.spec.Name, prefix) {
			out = append(out, ServiceRef{ID: s.id, Name: s.spec.Name, Running: s.running})
		}
	}
	return out, nil
}

func (e *fakeEngine) svc(id string) *fakeService {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, s := range e.services {
		if s.id == id {
			return s
		}
	}
	return nil
}

func (e *fakeEngine) Signal(_ context.Context, id, sig string) error {
	e.call("signal:" + sig)
	s := e.svc(id)
	if s == nil {
		return errors.New("no such service")
	}
	if sig == "SIGKILL" {
		go e.exit(s, ExitKilled)
		return nil
	}
	select {
	case s.signals <- sig:
	default:
	}
	return nil
}

func (e *fakeEngine) WaitExit(ctx context.Context, id string) (int, error) {
	s := e.svc(id)
	if s == nil {
		return -1, errors.New("no such service")
	}
	e.mu.Lock()
	running, code := s.running, s.code
	e.mu.Unlock()
	if !running {
		return code, nil
	}
	select {
	case c := <-s.done:
		s.done <- c
		return c, nil
	case <-ctx.Done():
		return -1, ctx.Err()
	}
}

func (e *fakeEngine) Remove(_ context.Context, id string) error {
	e.call("remove")
	if s := e.svc(id); s != nil {
		e.mu.Lock()
		s.removed = true
		e.mu.Unlock()
	}
	return nil
}

// newFakeStack: db (healthcheck, volume), app (depends on db healthy, bind),
// side (network_mode container:app), init (one-shot, exited).
func newFakeStack() *fakeEngine {
	t0 := time.Date(2026, 12, 1, 10, 0, 0, 0, time.UTC)
	e := &fakeEngine{ctrs: map[string]*fakeCtr{}, stopErr: map[string]error{}, stopLater: map[string]bool{},
		inspectErrN: map[string]int{}, startErrN: map[string]int{}}
	add := func(c *fakeCtr) { e.ctrs[c.id] = c }
	add(&fakeCtr{id: "id-db", name: "wa6-demo-db-1", service: "db", running: true, health: "yes", startedAt: t0,
		mounts: []container.MountPoint{{Type: mount.TypeVolume, Name: testVolume, Destination: "/var/lib/db"}}})
	add(&fakeCtr{id: "id-app", name: "wa6-demo-app-1", service: "app", running: true, startedAt: t0.Add(time.Second),
		dependsOn: "db:service_healthy:false,init:service_completed_successfully:false",
		mounts:    []container.MountPoint{{Type: mount.TypeBind, Source: testBind, Destination: "/conf"}}})
	add(&fakeCtr{id: "id-side", name: "wa6-demo-side-1", service: "side", running: true, startedAt: t0.Add(2 * time.Second),
		dependsOn: "app:service_started:true", networkMode: "container:id-app"})
	add(&fakeCtr{id: "id-init", name: "wa6-demo-init-1", service: "init", running: false, startedAt: t0})
	return e
}

func (e *fakeEngine) Scan(context.Context) (*inventory.Scan, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	st := &inventory.Stack{Key: "compose:wa6-demo", Kind: agentv1.StackKind_STACK_KIND_COMPOSE_PROJECT, Name: "wa6-demo"}
	for _, c := range e.ctrs {
		labels := map[string]string{inventory.LabelProject: "wa6-demo", inventory.LabelService: c.service}
		if c.dependsOn != "" {
			labels[inventory.LabelDependsOn] = c.dependsOn
		}
		status := container.ContainerState("exited")
		if c.running {
			status = "running"
		}
		ins := container.InspectResponse{ID: c.id, Name: "/" + c.name,
			State:      &container.State{Status: status, Running: c.running, StartedAt: c.startedAt.Format(time.RFC3339Nano)},
			HostConfig: &container.HostConfig{NetworkMode: container.NetworkMode(c.networkMode), RestartPolicy: container.RestartPolicy{Name: "unless-stopped"}},
			Config:     &container.Config{Labels: labels},
			Mounts:     c.mounts,
		}
		st.Containers = append(st.Containers, &inventory.Container{Inspect: ins, Name: c.name, Labels: labels, Compose: inventory.ParseCompose(labels)})
	}
	slices.SortFunc(st.Containers, func(a, b *inventory.Container) int { return strings.Compare(a.Name, b.Name) })
	return &inventory.Scan{Stacks: []*inventory.Stack{st}}, nil
}

func (e *fakeEngine) names() []string {
	var out []string
	for _, c := range e.ctrs {
		out = append(out, c.name)
	}
	slices.Sort(out)
	return out
}

func (e *fakeEngine) running(name string) bool {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.find(name).running
}

// Scripts.

const (
	snapID   = "4f1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f9"
	parentID = "aa1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f9"
)

func isProbe(s *fakeService) bool { return strings.HasSuffix(s.spec.Name, "-probe") }

// okScript: the probe lists the parent; the backup prints status and summary, exit 0.
func okScript(e *fakeEngine, s *fakeService) {
	if isProbe(s) {
		s.out(`[{"id":"` + parentID + `","short_id":"aa1b2c3d"}]`)
		e.exit(s, 0)
		return
	}
	s.out(`{"message_type":"status","percent_done":0.5,"total_files":4,"files_done":2,"total_bytes":2000,"bytes_done":1000}`)
	s.out(`{"message_type":"summary","files_new":4,"total_files_processed":4,"total_bytes_processed":2000,"data_added":1500,"total_duration":1.5,"snapshot_id":"` + snapID + `"}`)
	e.exit(s, 0)
}

// blockingScript: the backup runs until a signal; SIGINT ends it with 130
// unless ignoreInt is set (then only SIGKILL ends it).
func blockingScript(ignoreInt bool, stderr ...string) func(e *fakeEngine, s *fakeService) {
	return func(e *fakeEngine, s *fakeService) {
		if isProbe(s) {
			okScript(e, s)
			return
		}
		s.out(`{"message_type":"status","percent_done":0.1,"bytes_done":10}`)
		if len(stderr) > 0 {
			go func() { // restic repeats its retrying lines while the repository is away
				for {
					select {
					case <-s.stopped:
						return
					case <-time.After(50 * time.Millisecond):
						s.errLine(stderr...)
					}
				}
			}()
		}
		for {
			select {
			case <-s.stopped:
				return
			case sig := <-s.signals:
				if sig == "SIGINT" && !ignoreInt {
					s.errLine(`{"message_type":"exit_error","code":130,"message":"Fatal: unable to save snapshot: context canceled"}`)
					e.exit(s, ExitInterrupted)
					return
				}
			}
		}
	}
}
