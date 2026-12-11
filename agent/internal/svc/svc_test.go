package svc

import (
	"bufio"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"
)

func spec() Spec {
	return Spec{Name: "fw-test-svc-1", Image: "sha256:fw-image", Cmd: []string{"/usr/local/bin/ferryway-agent", "definition-helper"},
		Binds: []Bind{{Path: "/srv/fw-app", ReadOnly: true}}, CapAdd: []string{"DAC_READ_SEARCH"},
		Stdin: []byte(`{"project":"fw-app"}` + "\n"), MaxStdout: 1 << 10, Timeout: 5 * time.Second}
}

func TestContainerConfigProfile(t *testing.T) {
	o, err := ContainerConfig(spec())
	if err != nil {
		t.Fatal(err)
	}
	hc, cfg := o.HostConfig, o.Config
	if o.Name != "fw-test-svc-1" || cfg.Image != "sha256:fw-image" || cfg.Labels[LabelFerryway] != "service" {
		t.Fatalf("config %+v", cfg)
	}
	if !cfg.OpenStdin || !cfg.StdinOnce || !cfg.AttachStdin || !cfg.AttachStdout || cfg.AttachStderr || cfg.Tty {
		t.Fatal("stdin/stdout attach profile")
	}
	if hc.NetworkMode != "none" || !hc.ReadonlyRootfs || len(hc.CapDrop) != 1 || hc.CapDrop[0] != "ALL" ||
		len(hc.CapAdd) != 1 || hc.CapAdd[0] != "DAC_READ_SEARCH" || hc.SecurityOpt[0] != "no-new-privileges" ||
		hc.LogConfig.Type != "none" || hc.Tmpfs["/tmp"] == "" || hc.Tmpfs["/state"] == "" || len(hc.Binds) != 0 || hc.Privileged {
		t.Fatalf("host config %+v", hc)
	}
	m := hc.Mounts[0]
	if len(hc.Mounts) != 1 || m.Type != "bind" || m.Source != "/srv/fw-app" || m.Target != "/srv/fw-app" || !m.ReadOnly || m.BindOptions != nil {
		t.Fatalf("mount %+v", m)
	}
	if !strings.Contains(hc.Tmpfs["/tmp"], "noexec") || hc.Memory != MemoryLimitBytes || hc.PidsLimit == nil || *hc.PidsLimit != PidsLimit {
		t.Fatalf("limits %+v %v", hc.Resources, hc.Tmpfs)
	}
	// Docker's default seccomp profile minus the file-handle calls.
	if len(hc.SecurityOpt) != 2 || !strings.HasPrefix(hc.SecurityOpt[1], "seccomp=") {
		t.Fatalf("security opt %d", len(hc.SecurityOpt))
	}
	var prof struct {
		DefaultAction string `json:"defaultAction"`
		Syscalls      []struct {
			Names  []string `json:"names"`
			Action string   `json:"action"`
		} `json:"syscalls"`
	}
	if err := json.Unmarshal([]byte(strings.TrimPrefix(hc.SecurityOpt[1], "seccomp=")), &prof); err != nil {
		t.Fatal(err)
	}
	allowed := map[string]bool{}
	for _, sc := range prof.Syscalls {
		for _, n := range sc.Names {
			if sc.Action == "SCMP_ACT_ALLOW" {
				allowed[n] = true
			}
		}
	}
	if prof.DefaultAction != "SCMP_ACT_ERRNO" || allowed["open_by_handle_at"] || allowed["name_to_handle_at"] ||
		!allowed["openat"] || !allowed["read"] || allowed["add_key"] {
		t.Fatalf("profile: default %s, %d allowed", prof.DefaultAction, len(allowed))
	}
}

func TestMissingBindPath(t *testing.T) {
	binds := []Bind{{Path: "/srv/fw-app"}, {Path: "/srv/fw-app/sub"}}
	err := errors.New(`Error response from daemon: invalid mount config for type "bind": bind source path does not exist: /srv/fw-app/sub`)
	if p, ok := missingBindPath(err, binds); !ok || p != "/srv/fw-app/sub" {
		t.Fatalf("%q %v", p, ok)
	}
	if _, ok := missingBindPath(errors.New("bind source path does not exist: /etc"), binds); ok {
		t.Fatal("a path not in the spec is not trusted")
	}
	if _, ok := missingBindPath(errors.New("no such image"), binds); ok {
		t.Fatal("other error")
	}
}

// fakeAPI serves one run over an in-memory connection: it reads the request
// line from "stdin" and answers on multiplexed "stdout".
type fakeAPI struct {
	mu        sync.Mutex
	createErr error
	exitCode  int64
	output    string
	hang      bool
	gotStdin  string
	removed   []string
	started   bool
}

func (f *fakeAPI) ContainerCreate(context.Context, client.ContainerCreateOptions) (client.ContainerCreateResult, error) {
	if f.createErr != nil {
		return client.ContainerCreateResult{}, f.createErr
	}
	return client.ContainerCreateResult{ID: "fw-cid"}, nil
}

func (f *fakeAPI) ContainerAttach(context.Context, string, client.ContainerAttachOptions) (client.ContainerAttachResult, error) {
	cli, srv := net.Pipe()
	go func() {
		defer srv.Close()
		line, _ := bufio.NewReader(srv).ReadString('\n')
		f.mu.Lock()
		f.gotStdin = line
		f.mu.Unlock()
		if f.hang {
			time.Sleep(time.Second)
			return
		}
		_, _ = srv.Write(frame(stdcopy.Stdout, f.output))
		_, _ = srv.Write(frame(stdcopy.Stderr, "fw-stderr-never-read"))
	}()
	return client.ContainerAttachResult{HijackedResponse: client.HijackedResponse{Conn: cli, Reader: bufio.NewReader(cli)}}, nil
}

// frame encodes one multiplexed stream frame: stream byte, 3 zero bytes,
// big-endian payload length (Docker API reference, "Attach to a container").
func frame(stream stdcopy.StdType, payload string) []byte {
	h := []byte{byte(stream), 0, 0, 0, 0, 0, 0, 0}
	binary.BigEndian.PutUint32(h[4:], uint32(len(payload)))
	return append(h, payload...)
}

func (f *fakeAPI) ContainerStart(context.Context, string, client.ContainerStartOptions) (client.ContainerStartResult, error) {
	f.mu.Lock()
	f.started = true
	f.mu.Unlock()
	return client.ContainerStartResult{}, nil
}

func (f *fakeAPI) ContainerWait(context.Context, string, client.ContainerWaitOptions) client.ContainerWaitResult {
	res := make(chan container.WaitResponse, 1)
	res <- container.WaitResponse{StatusCode: f.exitCode}
	return client.ContainerWaitResult{Result: res, Error: make(chan error)}
}

func (f *fakeAPI) ContainerRemove(_ context.Context, id string, o client.ContainerRemoveOptions) (client.ContainerRemoveResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if o.Force && o.RemoveVolumes {
		f.removed = append(f.removed, id)
	}
	return client.ContainerRemoveResult{}, nil
}

func TestRun(t *testing.T) {
	api := &fakeAPI{output: `{"ok":true}`}
	out, err := (&Runner{API: api}).Run(context.Background(), spec())
	if err != nil || string(out) != `{"ok":true}` {
		t.Fatalf("out %q err %v", out, err)
	}
	if api.gotStdin != `{"project":"fw-app"}`+"\n" || !api.started || len(api.removed) != 1 {
		t.Fatalf("stdin %q started %v removed %v", api.gotStdin, api.started, api.removed)
	}
}

func TestRunFailures(t *testing.T) {
	api := &fakeAPI{createErr: errors.New(`invalid mount config for type "bind": bind source path does not exist: /srv/fw-app`)}
	_, err := (&Runner{API: api}).Run(context.Background(), spec())
	var mb *MissingBindError
	if !errors.As(err, &mb) || mb.Path != "/srv/fw-app" || len(api.removed) != 0 {
		t.Fatalf("err %v", err)
	}

	api = &fakeAPI{output: "{}", exitCode: 3}
	if _, err := (&Runner{API: api}).Run(context.Background(), spec()); err == nil || !strings.Contains(err.Error(), "status 3") || len(api.removed) != 1 {
		t.Fatalf("exit code: %v", err)
	}

	api = &fakeAPI{output: strings.Repeat("x", 2<<10)}
	if _, err := (&Runner{API: api}).Run(context.Background(), spec()); !errors.Is(err, ErrOutputTooLarge) || len(api.removed) != 1 {
		t.Fatalf("too large: %v", err)
	}

	api = &fakeAPI{hang: true}
	s := spec()
	s.Timeout = 100 * time.Millisecond
	if _, err := (&Runner{API: api}).Run(context.Background(), s); !errors.Is(err, context.DeadlineExceeded) || len(api.removed) != 1 {
		t.Fatalf("timeout: %v", err)
	}
}
