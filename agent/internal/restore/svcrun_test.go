package restore

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func ownFrom(t *testing.T, h *harness) *inventory.Container {
	t.Helper()
	scan, err := h.e.Scanner.Scan(context.Background())
	if err != nil || scan.Own == nil {
		t.Fatalf("own container: %v", err)
	}
	return scan.Own
}

func TestCreateOptions(t *testing.T) {
	h := newHarness(t)
	own := ownFrom(t, h)
	s := &svcSpec{opID: "0193b8a0-aaaa", network: true, caps: restoreCaps,
		mounts: []mount.Mount{{Type: mount.TypeVolume, Source: "wa10-v", Target: targetMount}}, binds: []string{"/srv/x:/probe/0:ro"}}
	o, err := h.e.createOptions(own, s)
	if err != nil {
		t.Fatal(err)
	}
	hc := o.HostConfig
	if o.Config.Image != own.Inspect.Image || !slices.Equal(o.Config.Entrypoint, []string{AgentBinary, HelperCommand}) {
		t.Fatalf("image/entrypoint: %s %v", o.Config.Image, o.Config.Entrypoint)
	}
	if !hc.ReadonlyRootfs || !slices.Equal(hc.CapDrop, []string{"ALL"}) || !slices.Equal(hc.CapAdd, restoreCaps) ||
		!slices.Contains(hc.SecurityOpt, "no-new-privileges") || hc.LogConfig.Type != "none" {
		t.Fatalf("profile: %+v", hc)
	}
	if string(hc.NetworkMode) != "wa10-net" || o.NetworkingConfig == nil || len(o.NetworkingConfig.EndpointsConfig) != 1 ||
		o.NetworkingConfig.EndpointsConfig["wa10-extra"] == nil {
		t.Fatalf("network: %s %+v", hc.NetworkMode, o.NetworkingConfig)
	}
	if len(hc.Mounts) != 1 || hc.Mounts[0].Source != "wa10-v" || !slices.Equal(hc.Binds, s.binds) {
		t.Fatalf("mounts: %+v %v", hc.Mounts, hc.Binds)
	}
	if o.Config.Labels["io.ferryway.component"] != "service" || o.Config.Labels[LabelOperation] != s.opID || o.Config.Labels[LabelRestore] != "true" ||
		!strings.HasPrefix(o.Name, "ferryway-svc-r0193b8a0-") {
		t.Fatalf("labels/name: %v %s", o.Config.Labels, o.Name)
	}
	if !o.Config.OpenStdin || !o.Config.StdinOnce || len(o.Config.Env) != 0 {
		t.Fatal("stdin only, no environment")
	}
	// No network requested: none.
	o, _ = h.e.createOptions(own, &svcSpec{opID: "x"})
	if string(o.HostConfig.NetworkMode) != "none" || o.NetworkingConfig != nil {
		t.Fatalf("network: %s", o.HostConfig.NetworkMode)
	}
	// Overrides for tests: image, entrypoint, extra mounts.
	h.e.HelperImage, h.e.HelperCmd = "restic/restic:0.20.0", []string{"/it/restore.test", HelperCommand}
	h.e.HelperMounts = []mount.Mount{{Type: mount.TypeBind, Source: "/it", Target: "/it", ReadOnly: true}}
	o, _ = h.e.createOptions(own, s)
	if o.Config.Image != "restic/restic:0.20.0" || o.Config.Entrypoint[0] != "/it/restore.test" || len(o.HostConfig.Mounts) != 2 {
		t.Fatalf("overrides: %+v", o.Config)
	}
	if socketSource(own) != "/run/docker.sock" {
		t.Fatalf("socket: %q", socketSource(own))
	}
}

func TestOwnNetworksModes(t *testing.T) {
	h := newHarness(t)
	own := ownFrom(t, h)
	for mode, want := range map[string]string{"host": "host", "container:abc": "container:abc", "none": "", "default": "default"} {
		c := *own
		hc := *own.Inspect.HostConfig
		hc.NetworkMode = container.NetworkMode(mode)
		c.Inspect.HostConfig = &hc
		got, _ := ownNetworks(&c)
		if got != want {
			t.Errorf("%s: %q", mode, got)
		}
	}
}

func TestLineSplitter(t *testing.T) {
	var got []string
	l := &lineSplitter{max: 8}
	w := l.writer(func(b []byte) { got = append(got, string(b)) })
	_, _ = w.Write([]byte("ab\ncd"))
	_, _ = w.Write([]byte("ef\n0123456789\nxy"))
	l.flush()
	if !slices.Equal(got, []string{"ab", "cdef", "xy"}) {
		t.Fatalf("lines %q (the 10-byte line is dropped)", got)
	}
}

func TestParseHelperResult(t *testing.T) {
	if _, err := parseHelperResult(nil, 137); err == nil || !strings.Contains(err.Error(), "exit_137") {
		t.Fatalf("got %v", err)
	}
	r, err := parseHelperResult([]byte(`{"message_type":"ferryway_result","error":"restic","exit_code":3}`), 3)
	if err != nil || r.Error != HErrRestic || r.ExitCode != 3 {
		t.Fatalf("got %+v %v", r, err)
	}
}

// The real runner is covered by the integration test; here only its failure on create.
func TestRunHelperCreateFails(t *testing.T) {
	h := newHarness(t)
	own := ownFrom(t, h)
	h.e.helper = nil
	e := &Executor{API: createFails{h.f}, Scanner: h.e.Scanner}
	_, err := e.runHelper(context.Background(), own, &svcSpec{opID: "x", req: &HelperRequest{Action: ActionProbe}})
	if err == nil || !strings.Contains(err.Error(), "helper: create") {
		t.Fatalf("got %v", err)
	}
}

type createFails struct{ *fakeEngine }

func (createFails) ContainerCreate(context.Context, client.ContainerCreateOptions) (client.ContainerCreateResult, error) {
	return client.ContainerCreateResult{}, context.DeadlineExceeded
}

// A step's own time limit is a typed helper timeout; the operation's end stays as is.
func TestRunHelperStepTimeout(t *testing.T) {
	h := newHarness(t)
	own := ownFrom(t, h)
	e := &Executor{API: createFails{h.f}, Scanner: h.e.Scanner}
	_, err := e.runHelper(context.Background(), own, &svcSpec{opID: "x", timeout: time.Nanosecond, req: &HelperRequest{Action: ActionProbe}})
	var fe *failErr
	if !errors.As(err, &fe) || fe.code != agentv1.RestoreFailure_RESTORE_FAILURE_HELPER || fe.Error() != "helper: timeout" {
		t.Fatalf("got %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := e.runHelper(ctx, own, &svcSpec{opID: "x", timeout: time.Minute, req: &HelperRequest{Action: ActionProbe}}); !errors.Is(err, context.Canceled) {
		t.Fatalf("got %v", err)
	}
}
