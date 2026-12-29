//go:build integration

package selfupdate

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/dockerx"
	"ferryway/agent/internal/inventory"
	"ferryway/agent/internal/svc"
)

// The agents here are this test binary run as "stub" from the real agent image: it does what
// the agent does at start and when the central accepts it. FW_STUB, set by the image, says how
// a new agent behaves. The updater is the real binary of the image.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "stub" {
		stub()
		return
	}
	os.Exit(m.Run())
}

func stub() {
	dc, err := dockerx.NewClient()
	if err != nil {
		panic(err)
	}
	mode := os.Getenv("FW_STUB")
	if mode == "crash" {
		os.Exit(3)
	}
	s := &Service{API: dc, Scanner: &inventory.Scanner{API: dc, Hostname: os.Hostname}, Dir: "/state",
		Log: slog.New(slog.NewJSONHandler(os.Stdout, nil))}
	s.Recover(context.Background())
	// The agent is up: only now it can be asked to update.
	if err := os.WriteFile("/state/ready", nil, 0o600); err != nil {
		panic(err)
	}
	if mode != "silent" {
		s.Welcomed()
	}
	time.Sleep(time.Hour)
}

type rig struct {
	*testing.T
	dc    *client.Client
	image string
	dir   string // the state directory on the engine's host
	name  string
	r     *record
}

func setup(t *testing.T, mode string) *rig {
	dc, err := dockerx.NewClient()
	if err != nil {
		t.Fatal(err)
	}
	ctx := t.Context()
	g := &rig{T: t, dc: dc, image: os.Getenv("FW_IT_IMAGE"), name: "it-agent-" + mode + "-" + fmt.Sprint(time.Now().UnixNano())}
	g.dir = filepath.Join(os.Getenv("FW_IT_WORK"), g.name)
	if err := os.MkdirAll(g.dir, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { g.clean() })
	policy := container.RestartPolicy{Name: container.RestartPolicyUnlessStopped}
	c, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: g.name,
		Config: &container.Config{Image: g.image, Entrypoint: []string{"/fw-it/bin/selfupdate.test", "stub"}},
		HostConfig: &container.HostConfig{RestartPolicy: policy, Binds: []string{
			"/var/run/docker.sock:/var/run/docker.sock", "/fw-it/bin:/fw-it/bin:ro", g.dir + ":/state"}}})
	if err != nil {
		t.Fatal(err)
	}
	next, err := dc.ContainerCommit(ctx, c.ID, client.ContainerCommitOptions{Reference: g.image + ":" + g.name,
		Changes: []string{"ENV FW_STUB=" + mode, `ENTRYPOINT ["/usr/local/bin/ferryway-agent"]`}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dc.ContainerStart(ctx, c.ID, client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	for n := 0; ; n++ {
		if _, err := os.Stat(filepath.Join(g.dir, "ready")); err == nil {
			break
		}
		if n == 300 {
			t.Fatal("the stub agent did not start")
		}
		time.Sleep(100 * time.Millisecond)
	}
	g.r = &record{OperationID: g.name, Phase: phasePrepared, Name: g.name, OldID: c.ID,
		Image: g.image + ":" + g.name, ImageID: next.ID, Restart: policy}
	if err := save(g.dir, recordFile, g.r); err != nil {
		t.Fatal(err)
	}
	return g
}

func (g *rig) clean() {
	list, _ := g.dc.ContainerList(context.Background(), client.ContainerListOptions{All: true})
	for _, i := range list.Items {
		if g.r != nil && i.ID == g.r.OldID || i.Labels[LabelUpdate] == g.name {
			_, _ = g.dc.ContainerRemove(context.Background(), i.ID, client.ContainerRemoveOptions{Force: true})
		}
	}
}

// updater runs the replacement in this process: cut ends it at a chosen moment.
func (g *rig) updater(ctx context.Context, proof time.Duration) error {
	u := &Updater{API: g.dc, Dir: g.dir, Log: slog.New(slog.DiscardHandler), Proof: proof, Poll: 100 * time.Millisecond, Retry: 200 * time.Millisecond}
	return u.Run(ctx)
}

// only checks that one agent of the test is left, running, with its name and restart policy.
func (g *rig) only(old bool) {
	g.Helper()
	list, err := g.dc.ContainerList(g.Context(), client.ContainerListOptions{All: true})
	if err != nil {
		g.Fatal(err)
	}
	var mine []string
	for _, i := range list.Items {
		if i.ID == g.r.OldID || i.Labels[LabelUpdate] == g.name && i.Labels[svc.LabelFerryway] == "agent" {
			mine = append(mine, i.ID)
		}
	}
	if len(mine) != 1 || (mine[0] == g.r.OldID) != old {
		g.Fatalf("agents left: %v (old one %s, wanted old: %v)", mine, g.r.OldID, old)
	}
	c, err := g.dc.ContainerInspect(g.Context(), mine[0], client.ContainerInspectOptions{})
	if err != nil {
		g.Fatal(err)
	}
	if i := c.Container; !i.State.Running || strings.TrimPrefix(i.Name, "/") != g.name || i.HostConfig.RestartPolicy.Name != "unless-stopped" {
		g.Fatalf("agent left: running %v, name %s, policy %s", i.State.Running, i.Name, i.HostConfig.RestartPolicy.Name)
	}
}

func TestIntegrationNewAgentStays(t *testing.T) {
	t.Parallel()
	g := setup(t, "good")
	if err := g.updater(t.Context(), time.Minute); err != nil {
		t.Fatal(err)
	}
	g.only(false)
}

func TestIntegrationGoesBack(t *testing.T) {
	t.Parallel()
	for _, mode := range []string{"silent", "crash"} {
		t.Run(mode, func(t *testing.T) {
			t.Parallel()
			g := setup(t, mode)
			if err := g.updater(t.Context(), 4*time.Second); err != nil {
				t.Fatal(err)
			}
			g.only(true)
			if r, _ := loadRecord(g.dir); r.Phase != phaseUndone || r.Failure != failNotConnected {
				t.Fatalf("record: %+v", r)
			}
		})
	}
}

// cutAPI cuts the updater before its n-th change to a container.
type cutAPI struct {
	API
	left int
	cut  context.CancelFunc
}

func (c *cutAPI) step() error {
	if c.left--; c.left < 0 {
		c.cut()
		return context.Canceled
	}
	return nil
}
func (c *cutAPI) ContainerStop(ctx context.Context, id string, o client.ContainerStopOptions) (r client.ContainerStopResult, err error) {
	if err = c.step(); err == nil {
		r, err = c.API.ContainerStop(ctx, id, o)
	}
	return
}
func (c *cutAPI) ContainerRename(ctx context.Context, id string, o client.ContainerRenameOptions) (r client.ContainerRenameResult, err error) {
	if err = c.step(); err == nil {
		r, err = c.API.ContainerRename(ctx, id, o)
	}
	return
}

// ContainerCreate is cut after the container exists: its id is never written.
func (c *cutAPI) ContainerCreate(ctx context.Context, o client.ContainerCreateOptions) (r client.ContainerCreateResult, err error) {
	if r, err = c.API.ContainerCreate(ctx, o); err == nil {
		err = c.step()
	}
	return
}
func (c *cutAPI) ContainerStart(ctx context.Context, id string, o client.ContainerStartOptions) (r client.ContainerStartResult, err error) {
	if err = c.step(); err == nil {
		r, err = c.API.ContainerStart(ctx, id, o)
	}
	return
}
func (c *cutAPI) ContainerRemove(ctx context.Context, id string, o client.ContainerRemoveOptions) (r client.ContainerRemoveResult, err error) {
	if err = c.step(); err == nil {
		r, err = c.API.ContainerRemove(ctx, id, o)
	}
	return
}

func TestIntegrationCutAtEachStep(t *testing.T) {
	t.Parallel()
	for _, c := range []struct {
		mode  string
		steps int
		old   bool
	}{{"good", 5, false}, {"silent", 7, true}} {
		for n := range c.steps {
			t.Run(fmt.Sprintf("%s-%d", c.mode, n), func(t *testing.T) {
				t.Parallel()
				g := setup(t, c.mode)
				ctx, cancel := context.WithCancel(t.Context())
				defer cancel()
				u := &Updater{API: &cutAPI{API: g.dc, left: n, cut: cancel}, Dir: g.dir, Log: slog.New(slog.DiscardHandler),
					Proof: 15 * time.Second, Poll: 100 * time.Millisecond, Retry: 200 * time.Millisecond}
				if c.old {
					u.Proof = 3 * time.Second
				}
				if err := u.Run(ctx); err == nil {
					t.Fatal("not cut")
				}
				if err := g.updater(t.Context(), u.Proof); err != nil {
					t.Fatal(err)
				}
				g.only(c.old)
			})
		}
	}
}

// The node restarts before the updater did anything: the old agent starts first and ends it.
func TestIntegrationOldAgentStartsAgain(t *testing.T) {
	t.Parallel()
	g := setup(t, "good")
	old, err := g.dc.ContainerInspect(t.Context(), g.r.OldID, client.ContainerInspectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	opts, err := updaterOptions(old.Container, dockerSocket, "/state", g.name)
	if err != nil {
		t.Fatal(err)
	}
	opts.Name = g.name + "-updater" // test ids share their first characters
	if _, err := g.dc.ContainerCreate(t.Context(), opts); err != nil {
		t.Fatal(err)
	}
	if _, err := g.dc.ContainerRestart(t.Context(), g.r.OldID, client.ContainerRestartOptions{}); err != nil {
		t.Fatal(err)
	}
	for range 100 {
		time.Sleep(100 * time.Millisecond)
		if r, _ := loadRecord(g.dir); r != nil && r.Phase == phaseUndone {
			break
		}
	}
	g.only(true)
	if ids, _ := labelled(t.Context(), g.dc, "service", g.name); len(ids) != 0 {
		t.Fatalf("updater left: %v", ids)
	}
}

// The real updater container, as agent.update starts it.
func TestIntegrationUpdaterContainer(t *testing.T) {
	t.Parallel()
	g := setup(t, "good")
	old, err := g.dc.ContainerInspect(t.Context(), g.r.OldID, client.ContainerInspectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	opts, err := updaterOptions(old.Container, dockerSocket, "/state", g.name)
	if err != nil {
		t.Fatal(err)
	}
	opts.Name = g.name + "-updater" // test ids share their first characters
	c, err := g.dc.ContainerCreate(t.Context(), opts)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := g.dc.ContainerStart(t.Context(), c.ID, client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	for range 200 {
		time.Sleep(100 * time.Millisecond)
		if ids, _ := labelled(t.Context(), g.dc, "service", g.name); len(ids) == 0 {
			break // removed by the new agent once the old one is gone
		}
	}
	if ids, _ := labelled(t.Context(), g.dc, "service", g.name); len(ids) != 0 {
		r, _ := loadRecord(g.dir)
		i, _ := g.dc.ContainerInspect(t.Context(), c.ID, client.ContainerInspectOptions{})
		out, err := g.dc.ContainerLogs(t.Context(), c.ID, client.ContainerLogsOptions{ShowStdout: true, ShowStderr: true})
		if err == nil {
			b, _ := io.ReadAll(io.LimitReader(out, 2000))
			t.Logf("updater log: %q", b)
		}
		t.Fatalf("updater left: %v; record %+v; state %+v", ids, r, i.Container.State)
	}
	g.only(false)
}
