package backup

import (
	"context"
	"fmt"
	"io"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/svc"
)

// Labels of the service containers. LabelComponent is the label every
// Ferryway container carries; the inventory leaves them out (stage 4).
const (
	LabelComponent = "io.ferryway.component"
	LabelOperation = "io.ferryway.operation"
)

// DockerAPI is the subset of the moby client used by DockerEngine.
type DockerAPI interface {
	ContainerInspect(ctx context.Context, id string, options client.ContainerInspectOptions) (client.ContainerInspectResult, error)
	ContainerStop(ctx context.Context, id string, options client.ContainerStopOptions) (client.ContainerStopResult, error)
	ContainerStart(ctx context.Context, id string, options client.ContainerStartOptions) (client.ContainerStartResult, error)
	ContainerCreate(ctx context.Context, options client.ContainerCreateOptions) (client.ContainerCreateResult, error)
	ContainerAttach(ctx context.Context, id string, options client.ContainerAttachOptions) (client.ContainerAttachResult, error)
	ContainerWait(ctx context.Context, id string, options client.ContainerWaitOptions) client.ContainerWaitResult
	ContainerKill(ctx context.Context, id string, options client.ContainerKillOptions) (client.ContainerKillResult, error)
	ContainerRemove(ctx context.Context, id string, options client.ContainerRemoveOptions) (client.ContainerRemoveResult, error)
	ContainerList(ctx context.Context, options client.ContainerListOptions) (client.ContainerListResult, error)
	Info(ctx context.Context, options client.InfoOptions) (client.SystemInfoResult, error)
	VolumeInspect(ctx context.Context, id string, options client.VolumeInspectOptions) (client.VolumeInspectResult, error)
}

// DockerEngine implements Engine with the moby client (github.com/moby/moby/client v0.6.4).
//
// Behaviour relied on, checked in the module source: ContainerStop sends no "t"
// when Timeout is nil (container_stop.go), so the container's StopTimeout
// applies; any status below 400, 304 "already stopped" included, is a success
// (request.go checkResponseErr). Several networks in EndpointsConfig at create
// are accepted from API 1.44 (Engine API changelog, v1.44); Ferryway needs 1.48.
type DockerEngine struct {
	API DockerAPI
}

// Inspect implements Engine.
func (d *DockerEngine) Inspect(ctx context.Context, id string) (ContainerStatus, error) {
	r, err := d.API.ContainerInspect(ctx, id, client.ContainerInspectOptions{})
	if err != nil {
		return ContainerStatus{}, err
	}
	return statusOf(r.Container), nil
}

func statusOf(c container.InspectResponse) ContainerStatus {
	st := ContainerStatus{ID: c.ID, Name: strings.TrimPrefix(c.Name, "/"), RestartCount: c.RestartCount}
	if s := c.State; s != nil {
		st.Status = string(s.Status)
		st.Running = s.Running
		st.Restarting = s.Restarting
		if t, err := time.Parse(time.RFC3339Nano, s.StartedAt); err == nil {
			st.StartedAt = t
		}
		if h := s.Health; h != nil {
			st.Health = string(h.Status)
			if n := len(h.Log); n > 0 && h.Log[n-1] != nil {
				st.LastHealthOutput = truncate(h.Log[n-1].Output, MaxHealthOutput)
			}
		}
	}
	return st
}

// Stop implements Engine.
func (d *DockerEngine) Stop(ctx context.Context, id string) error {
	_, err := d.API.ContainerStop(ctx, id, client.ContainerStopOptions{})
	return err
}

// Start implements Engine.
func (d *DockerEngine) Start(ctx context.Context, id string) error {
	_, err := d.API.ContainerStart(ctx, id, client.ContainerStartOptions{})
	return err
}

// DockerRootDir implements Engine.
func (d *DockerEngine) DockerRootDir(ctx context.Context) (string, error) {
	r, err := d.API.Info(ctx, client.InfoOptions{})
	if err != nil {
		return "", err
	}
	return r.Info.DockerRootDir, nil
}

// ServiceCreateOptions builds the create options of a service container
// (exported for tests). Settings (design "Service container", B3, E1):
// read-only root filesystem; tmpfs at /run/fw (secrets, 0700), /tmp (restic
// cache and temporary packs) and /state (the agent image's VOLUME, so no
// anonymous volume is created); every capability dropped except
// DAC_READ_SEARCH, which restic needs to read 0000 files and other users' 0700
// directories (B3, exit 3 without it); no-new-privileges; no log driver (the
// output is read through attach); no restart policy; every data mount read-only.
// Seccomp: Docker's default profile without open_by_handle_at and
// name_to_handle_at (svc.SeccompProfile): with DAC_READ_SEARCH the default
// profile allows them, and they open any inode of a filesystem behind a mount.
func ServiceCreateOptions(s ServiceSpec) (client.ContainerCreateOptions, error) {
	profile, err := svc.SeccompProfile()
	if err != nil {
		return client.ContainerCreateOptions{}, fmt.Errorf("seccomp profile: %w", err)
	}
	mounts := make([]mount.Mount, 0, len(s.Mounts))
	for _, m := range s.Mounts {
		mm := mount.Mount{Type: mount.TypeBind, Source: m.Source, Target: m.Target, ReadOnly: true}
		if m.Volume {
			mm.Type = mount.TypeVolume
			mm.VolumeOptions = &mount.VolumeOptions{NoCopy: true}
		}
		mounts = append(mounts, mm)
	}
	hc := &container.HostConfig{
		ReadonlyRootfs: true,
		CapDrop:        []string{"ALL"},
		CapAdd:         []string{"DAC_READ_SEARCH"},
		SecurityOpt:    []string{"no-new-privileges", "seccomp=" + profile},
		Tmpfs: map[string]string{
			"/run/fw": "rw,noexec,nosuid,nodev,size=1m,mode=0700",
			"/tmp":    "rw,nosuid,nodev,size=1g",
			"/state":  "rw,noexec,nosuid,nodev,size=1m",
		},
		LogConfig:     container.LogConfig{Type: "none"},
		RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyDisabled},
		Mounts:        mounts,
		NetworkMode:   "none",
	}
	var nc *network.NetworkingConfig
	if len(s.Networks) > 0 {
		hc.NetworkMode = container.NetworkMode(s.Networks[0])
		nc = &network.NetworkingConfig{EndpointsConfig: map[string]*network.EndpointSettings{}}
		for _, n := range s.Networks {
			nc.EndpointsConfig[n] = &network.EndpointSettings{}
		}
	}
	return client.ContainerCreateOptions{
		Name: s.Name,
		Config: &container.Config{
			Image:        s.Image,
			Entrypoint:   s.Cmd,
			Cmd:          []string{},
			Labels:       map[string]string{LabelComponent: "service", LabelOperation: s.OperationID},
			AttachStdin:  true,
			AttachStdout: true,
			AttachStderr: true,
			OpenStdin:    true,
			StdinOnce:    true,
		},
		HostConfig:       hc,
		NetworkingConfig: nc,
	}, nil
}

type dockerService struct {
	id     string
	stdout *io.PipeReader
	stderr *io.PipeReader
	done   chan int
}

func (s *dockerService) ID() string        { return s.id }
func (s *dockerService) Stdout() io.Reader { return s.stdout }
func (s *dockerService) Stderr() io.Reader { return s.stderr }
func (s *dockerService) Done() <-chan int  { return s.done }

// RunService implements Engine. The container is not removed here: the caller
// removes it after reading the exit code.
func (d *DockerEngine) RunService(ctx context.Context, spec ServiceSpec) (Service, error) {
	opts, err := ServiceCreateOptions(spec)
	if err != nil {
		return nil, err
	}
	created, err := d.API.ContainerCreate(ctx, opts)
	if err != nil {
		return nil, fmt.Errorf("create service container: %w", err)
	}
	id := created.ID
	fail := func(err error) (Service, error) {
		rctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		_, _ = d.API.ContainerRemove(rctx, id, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
		return nil, err
	}
	// ctx bounds the attach handshake only: the hijacked connection is not tied
	// to it (client hijack.go, "Cancel the handshake without tying the returned
	// connection to ctx"), so a copy may outlive ctx.
	att, err := d.API.ContainerAttach(ctx, id, client.ContainerAttachOptions{Stream: true, Stdin: true, Stdout: true, Stderr: true})
	if err != nil {
		return fail(fmt.Errorf("attach service container: %w", err))
	}
	// The wait outlives ctx: the caller decides when to stop the container.
	// ContainerWait returns once the server acknowledged the request
	// (container_wait.go), so a fast exit after the start cannot be missed.
	waitCtx := context.WithoutCancel(ctx)
	wait := d.API.ContainerWait(waitCtx, id, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := d.API.ContainerStart(ctx, id, client.ContainerStartOptions{}); err != nil {
		att.Close()
		return fail(fmt.Errorf("start service container: %w", err))
	}
	if _, err := att.Conn.Write(spec.Stdin); err != nil {
		att.Close()
		return fail(fmt.Errorf("write to service container: %w", err))
	}
	if err := att.CloseWrite(); err != nil {
		att.Close()
		return fail(fmt.Errorf("close service container input: %w", err))
	}
	outR, outW := io.Pipe()
	errR, errW := io.Pipe()
	s := &dockerService{id: id, stdout: outR, stderr: errR, done: make(chan int, 1)}
	copied := make(chan struct{})
	go func() {
		_, err := stdcopy.StdCopy(outW, errW, att.Reader)
		outW.CloseWithError(err)
		errW.CloseWithError(err)
		close(copied)
	}()
	go func() {
		code := -1
		select {
		case r := <-wait.Result:
			if r.Error == nil || r.Error.Message == "" {
				code = int(r.StatusCode)
			}
		case <-wait.Error:
		}
		// Let the output drain, then close the attach connection.
		select {
		case <-copied:
		case <-time.After(5 * time.Second):
		}
		att.Close()
		s.done <- code
	}()
	return s, nil
}

// ListServices implements Engine: containers labelled as Ferryway service
// containers whose name starts with prefix (only the agent's own naming scheme
// is ever touched).
func (d *DockerEngine) ListServices(ctx context.Context, prefix string) ([]ServiceRef, error) {
	f := client.Filters{}
	f.Add("label", LabelComponent+"=service")
	f.Add("name", prefix)
	r, err := d.API.ContainerList(ctx, client.ContainerListOptions{All: true, Filters: f})
	if err != nil {
		return nil, err
	}
	var out []ServiceRef
	for _, c := range r.Items {
		for _, n := range c.Names {
			n = strings.TrimPrefix(n, "/")
			if strings.HasPrefix(n, prefix) {
				out = append(out, ServiceRef{ID: c.ID, Name: n, Running: c.State == container.StateRunning})
				break
			}
		}
	}
	return out, nil
}

// Signal implements Engine.
func (d *DockerEngine) Signal(ctx context.Context, id, signal string) error {
	_, err := d.API.ContainerKill(ctx, id, client.ContainerKillOptions{Signal: signal})
	return err
}

// WaitExit implements Engine.
func (d *DockerEngine) WaitExit(ctx context.Context, id string) (int, error) {
	w := d.API.ContainerWait(ctx, id, client.ContainerWaitOptions{Condition: container.WaitConditionNotRunning})
	select {
	case r := <-w.Result:
		return int(r.StatusCode), nil
	case err := <-w.Error:
		return -1, err
	case <-ctx.Done():
		return -1, ctx.Err()
	}
}

// VolumeInfo implements Engine with the stage 4 classification (K4).
func (d *DockerEngine) VolumeInfo(ctx context.Context, name string) (VolumeInfo, error) {
	r, err := d.API.VolumeInspect(ctx, name, client.VolumeInspectOptions{})
	if err != nil {
		return VolumeInfo{}, err
	}
	vi := VolumeInfo{Kind: inventory.VolumeKind(r.Volume.Driver, r.Volume.Options)}
	if vi.Kind == agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED {
		vi.Device = r.Volume.Options["device"]
	}
	return vi, nil
}

// Remove implements Engine.
func (d *DockerEngine) Remove(ctx context.Context, id string) error {
	_, err := d.API.ContainerRemove(ctx, id, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
	if cerrdefs.IsNotFound(err) {
		return nil
	}
	return err
}
