package restore

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strings"
	"time"

	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/svc"
)

// Service container labels. The operation label is shared with the backup's service
// containers (stage 6); the restore label tells restore ones apart, so each start sweep
// removes only its own leftovers.
const (
	LabelOperation = "io.ferryway.operation"
	LabelRestore   = "io.ferryway.restore"
	maxHelperLine  = 16 << 20
	dockerSocket   = "/var/run/docker.sock"
)

// svcSpec describes one restore service container. Same profile as svc.Runner (read-only
// root, every capability dropped but those listed, no-new-privileges, no log driver,
// removed afterwards) plus: volume mounts, legacy binds (they create a missing host
// directory: spikes/stage4 K4), the agent's networks when the repository must be
// reached, and stdout read line by line while it runs.
type svcSpec struct {
	opID    string
	mounts  []mount.Mount
	binds   []string // "<host path>:<container path>[:ro]"
	network bool     // join the agent container's networks
	caps    []string
	req     *HelperRequest
	onLine  func(line []byte) // every stdout line but the result
	timeout time.Duration
	tmpfs   []string // extra tmpfs mounts (absolute paths), e.g. the copy of a project's files
}

func (e *Executor) containerName(opID string) string {
	prefix := e.NamePrefix
	if prefix == "" {
		prefix = "ferryway-svc-"
	}
	id := strings.Map(func(c rune) rune {
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') {
			return c
		}
		return -1
	}, opID)
	if len(id) > 8 {
		id = id[:8]
	}
	var b [3]byte
	_, _ = rand.Read(b[:])
	return prefix + "r" + id + "-" + hex.EncodeToString(b[:])
}

// createOptions builds the container of a spec. own is the agent's container.
func (e *Executor) createOptions(own *inventory.Container, s *svcSpec) (client.ContainerCreateOptions, error) {
	image := e.HelperImage
	if image == "" {
		image = own.Inspect.Image
	}
	cmd := e.HelperCmd
	if cmd == nil {
		cmd = []string{AgentBinary, HelperCommand}
	}
	opts, err := svc.ContainerConfig(svc.Spec{Name: e.containerName(s.opID), Image: image, Cmd: cmd, CapAdd: s.caps})
	if err != nil {
		return opts, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "service container profile")
	}
	// restic's memory grows with the repository index: no memory limit (like the backup's
	// service container); the process limit of svc stays.
	opts.HostConfig.Resources.Memory = 0
	opts.Config.Labels[LabelOperation] = s.opID
	opts.Config.Labels[LabelRestore] = "true"
	opts.HostConfig.Mounts = append(append([]mount.Mount{}, e.HelperMounts...), s.mounts...)
	opts.HostConfig.Binds = s.binds
	opts.HostConfig.Tmpfs = map[string]string{"/tmp": "rw,nosuid,nodev,size=64m", "/state": "rw,nosuid,nodev,noexec,size=1m"}
	for _, p := range s.tmpfs {
		opts.HostConfig.Tmpfs[p] = "rw,nosuid,nodev,noexec,size=16m"
	}
	if s.network {
		mode, endpoints := ownNetworks(own)
		if mode == "" {
			return opts, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "network")
		}
		opts.HostConfig.NetworkMode = container.NetworkMode(mode)
		if len(endpoints) > 0 {
			opts.NetworkingConfig = &network.NetworkingConfig{EndpointsConfig: endpoints}
		}
	}
	return opts, nil
}

// ownNetworks returns the agent container's network mode and its other networks, so the
// service container reaches the central's agent port wherever the agent does.
func ownNetworks(own *inventory.Container) (string, map[string]*network.EndpointSettings) {
	if own == nil || own.Inspect.HostConfig == nil {
		return "", nil
	}
	mode := string(own.Inspect.HostConfig.NetworkMode)
	switch {
	case mode == "" || mode == "none":
		return "", nil
	case mode == "host" || strings.HasPrefix(mode, "container:"):
		return mode, nil
	}
	eps := map[string]*network.EndpointSettings{}
	if own.Inspect.NetworkSettings != nil {
		for name := range own.Inspect.NetworkSettings.Networks {
			if name != mode && !(mode == "default" && name == "bridge") {
				eps[name] = &network.EndpointSettings{}
			}
		}
	}
	return mode, eps
}

// socketSource returns the host path of the Docker socket mounted into the agent.
func socketSource(own *inventory.Container) string {
	if own == nil {
		return ""
	}
	for _, m := range own.Inspect.Mounts {
		if m.Destination == dockerSocket && m.Type == mount.TypeBind {
			return m.Source
		}
	}
	return ""
}

// runHelper runs one service container and returns the helper's result. On cancel the
// helper gets SIGINT (it interrupts restic), then SIGKILL after StopGrace.
func (e *Executor) runHelper(ctx context.Context, own *inventory.Container, s *svcSpec) (*HelperResult, error) {
	if own == nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "")
	}
	if e.helper != nil {
		return e.helper(ctx, own, s)
	}
	opts, err := e.createOptions(own, s)
	if err != nil {
		return nil, err
	}
	stdin, err := json.Marshal(s.req)
	if err != nil {
		return nil, err
	}
	stdin = append(stdin, '\n')
	runCtx := ctx
	if s.timeout > 0 {
		var cancel context.CancelFunc
		runCtx, cancel = context.WithTimeout(ctx, s.timeout)
		defer cancel()
	}
	// Docker calls use a context that survives the cancel so the container can be
	// stopped and removed.
	dctx := context.WithoutCancel(ctx)
	created, err := e.API.ContainerCreate(runCtx, opts)
	if err != nil {
		if runCtx.Err() != nil {
			return nil, stepEnd(ctx, runCtx)
		}
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "create")
	}
	id := created.ID
	defer func() {
		rctx, cancel := context.WithTimeout(dctx, 30*time.Second)
		defer cancel()
		_, _ = e.API.ContainerRemove(rctx, id, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
	}()
	att, err := e.API.ContainerAttach(runCtx, id, client.ContainerAttachOptions{Stream: true, Stdin: true, Stdout: true, Stderr: true})
	if err != nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "attach")
	}
	defer att.Close()

	lines := &lineSplitter{max: maxHelperLine}
	readDone := make(chan error, 1)
	go func() {
		_, err := stdcopy.StdCopy(lines.writer(func(l []byte) {
			if bytes.Contains(l, []byte(`"message_type":"`+MessageResult+`"`)) {
				lines.last = append(lines.last[:0], l...)
				return
			}
			if s.onLine != nil {
				s.onLine(l)
			}
		}), io.Discard, att.Reader)
		lines.flush()
		readDone <- err
	}()
	wait := e.API.ContainerWait(dctx, id, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := e.API.ContainerStart(runCtx, id, client.ContainerStartOptions{}); err != nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "start")
	}
	if _, err := att.Conn.Write(stdin); err != nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "stdin")
	}
	_ = att.CloseWrite()

	select {
	case res := <-wait.Result:
		<-readDone
		return parseHelperResult(lines.last, res.StatusCode)
	case err := <-wait.Error:
		if runCtx.Err() == nil {
			return nil, fmt.Errorf("wait for service container: %w", err)
		}
	case <-runCtx.Done():
	}
	// Cancelled or timed out: SIGINT, StopGrace, then the deferred forced removal.
	kctx, cancel := context.WithTimeout(dctx, 10*time.Second)
	_, _ = e.API.ContainerKill(kctx, id, client.ContainerKillOptions{Signal: "SIGINT"})
	cancel()
	grace := e.StopGrace
	if grace <= 0 {
		grace = 15 * time.Second
	}
	if e.isStopping() && grace > shutdownGrace {
		grace = shutdownGrace
	}
	select {
	case <-wait.Result:
	case <-wait.Error:
	case <-time.After(grace):
	}
	return nil, stepEnd(ctx, runCtx)
}

// stepEnd is the error of a service container stopped early: the operation's own end
// (cancelled, timed out, agent stopping) as is; a step's own time limit (probe, files,
// dump) as a typed helper timeout, not as a Docker error.
func stepEnd(ctx, runCtx context.Context) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "timeout")
	}
	return runCtx.Err()
}

func parseHelperResult(last []byte, status int64) (*HelperResult, error) {
	if len(last) == 0 {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, fmt.Sprintf("exit_%d", status))
	}
	var r HelperResult
	if err := json.Unmarshal(last, &r); err != nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "result")
	}
	return &r, nil
}

// lineSplitter turns a byte stream into lines (bounded; longer lines are dropped).
type lineSplitter struct {
	buf  bytes.Buffer
	max  int
	drop bool
	fn   func([]byte)
	last []byte
}

func (l *lineSplitter) writer(fn func([]byte)) io.Writer {
	l.fn = fn
	return l
}

func (l *lineSplitter) Write(p []byte) (int, error) {
	n := len(p)
	for len(p) > 0 {
		i := bytes.IndexByte(p, '\n')
		if i < 0 {
			l.add(p)
			break
		}
		l.add(p[:i])
		if !l.drop && l.buf.Len() > 0 {
			l.fn(l.buf.Bytes())
		}
		l.buf.Reset()
		l.drop = false
		p = p[i+1:]
	}
	return n, nil
}

func (l *lineSplitter) add(p []byte) {
	if l.drop {
		return
	}
	if l.buf.Len()+len(p) > l.max {
		l.drop = true
		l.buf.Reset()
		return
	}
	l.buf.Write(p)
}

func (l *lineSplitter) flush() {
	if !l.drop && l.buf.Len() > 0 {
		l.fn(l.buf.Bytes())
	}
	l.buf.Reset()
}
