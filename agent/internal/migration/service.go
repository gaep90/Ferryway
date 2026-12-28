package migration

import (
	"bufio"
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
	"ferryway/agent/internal/restore"
	"ferryway/agent/internal/svc"
)

// svcSpec describes one migration service container: the svc profile (read-only root,
// every capability dropped but those listed, no-new-privileges, the svc seccomp profile,
// no log driver, removed afterwards), labelled as a restore service container so the
// restore executor's start sweep removes a leftover one (restore.Executor.Recover).
type svcSpec struct {
	opID    string
	mounts  []mount.Mount
	caps    []string
	network string    // "": none; netAgent: the agent's networks; else the network to join
	req     *Request  // first stdin line
	stdin   io.Reader // after the request line (image frames); nil: stdin closes
	// rawStdout, when set, receives the helper's raw stdout (image import, pass 2); the JSON
	// lines then come on stderr.
	rawStdout func(io.Reader) error
	onLine    func(line []byte) // every JSON line but the result
	timeout   time.Duration
}

// exportTmp is the room for restic's temporary packs (TMPDIR), as in a backup's container: with a
// repository slower than the Engine's stream restic keeps several unfinished packs (16 MiB each
// by default, restic 0.20.0), and 64 MB were full at once ("no space left on device").
const exportTmp = "1g"

const netAgent = "\x00agent"

func (o *Ops) containerName(opID string) string {
	prefix := o.NamePrefix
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
	return prefix + "m" + id + "-" + hex.EncodeToString(b[:])
}

func (o *Ops) createOptions(own *inventory.Container, s *svcSpec) (client.ContainerCreateOptions, error) {
	image := o.HelperImage
	if image == "" && own != nil {
		image = own.Inspect.Image
	}
	cmd := o.HelperCmd
	if cmd == nil {
		cmd = []string{restore.AgentBinary, HelperCommand}
	}
	opts, err := svc.ContainerConfig(svc.Spec{Name: o.containerName(s.opID), Image: image, Cmd: cmd, CapAdd: s.caps})
	if err != nil {
		return opts, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "profile")
	}
	opts.HostConfig.Resources.Memory = 0 // restic's index grows with the repository (as the restore's)
	opts.Config.Labels[restore.LabelOperation] = s.opID
	opts.Config.Labels[restore.LabelRestore] = "true"
	opts.Config.AttachStderr = true
	opts.HostConfig.Mounts = append(append([]mount.Mount{}, o.HelperMounts...), s.mounts...)
	tmp := "64m"
	if s.req != nil && s.req.Action == ActionExport {
		tmp = exportTmp
	}
	opts.HostConfig.Tmpfs = map[string]string{"/tmp": "rw,nosuid,nodev,size=" + tmp, "/state": "rw,nosuid,nodev,noexec,size=1m"}
	switch s.network {
	case "":
	case netAgent:
		mode, endpoints := restore.OwnNetworks(own)
		if mode == "" {
			return opts, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "own_network")
		}
		opts.HostConfig.NetworkMode = container.NetworkMode(mode)
		if len(endpoints) > 0 {
			opts.NetworkingConfig = &network.NetworkingConfig{EndpointsConfig: endpoints}
		}
	default:
		opts.HostConfig.NetworkMode = container.NetworkMode(s.network)
	}
	return opts, nil
}

// own returns the agent's own container (image, networks of the service containers).
func (o *Ops) own(ctx context.Context) (*inventory.Container, error) {
	if o.HelperImage != "" && o.Scanner == nil {
		return nil, nil
	}
	scan, err := o.Scanner.Scan(ctx)
	if err != nil {
		return nil, dockerFail("scan", err)
	}
	if scan.Own == nil && o.HelperImage == "" {
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "own_container")
	}
	return scan.Own, nil
}

// runHelper runs one service container and returns the helper's result line. On cancel the
// helper gets SIGINT (restic stops), then SIGKILL after StopGrace.
func (o *Ops) runHelper(ctx context.Context, op *restore.Op, s *svcSpec) (*HelperResult, error) {
	if o.probe != nil {
		return o.probe(ctx, s)
	}
	own, err := o.own(ctx)
	if err != nil {
		return nil, err
	}
	opts, err := o.createOptions(own, s)
	if err != nil {
		return nil, err
	}
	req, err := json.Marshal(s.req)
	if err != nil {
		return nil, err
	}
	req = append(req, '\n')
	runCtx := ctx
	if s.timeout > 0 {
		var cancel context.CancelFunc
		runCtx, cancel = context.WithTimeout(ctx, s.timeout)
		defer cancel()
	}
	dctx := context.WithoutCancel(ctx)
	created, err := o.API.ContainerCreate(runCtx, opts)
	if err != nil {
		if runCtx.Err() != nil {
			return nil, stepEnd(ctx, runCtx)
		}
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "create")
	}
	id := created.ID
	defer func() {
		rctx, cancel := context.WithTimeout(dctx, 30*time.Second)
		defer cancel()
		_, _ = o.API.ContainerRemove(rctx, id, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
	}()
	att, err := o.API.ContainerAttach(runCtx, id, client.ContainerAttachOptions{Stream: true, Stdin: true, Stdout: true, Stderr: true})
	if err != nil {
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "attach")
	}
	defer att.Close()

	var last []byte
	lines := func(l []byte) {
		if bytes.Contains(l, []byte(`"message_type":"`+restore.MessageResult+`"`)) {
			last = append(last[:0], l...)
			return
		}
		if s.onLine != nil {
			s.onLine(l)
		}
	}
	jsonW := &lineWriter{fn: lines}
	stdoutW, stderrW := io.Writer(jsonW), io.Discard
	var rawDone chan error
	var rawW *io.PipeWriter
	if s.rawStdout != nil {
		var rawR *io.PipeReader
		rawR, rawW = io.Pipe()
		stdoutW, stderrW = rawW, jsonW
		rawDone = make(chan error, 1)
		go func() {
			err := s.rawStdout(rawR)
			_, _ = io.Copy(io.Discard, rawR) // never block the demultiplexer
			rawDone <- err
		}()
	}
	readDone := make(chan error, 1)
	go func() {
		_, err := stdcopy.StdCopy(stdoutW, stderrW, att.Reader)
		jsonW.flush()
		if rawW != nil {
			_ = rawW.CloseWithError(err)
		}
		readDone <- err
	}()
	wait := o.API.ContainerWait(dctx, id, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := o.API.ContainerStart(runCtx, id, client.ContainerStartOptions{}); err != nil {
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "start")
	}
	writeDone := make(chan error, 1)
	go func() {
		_, err := att.Conn.Write(req)
		if err == nil && s.stdin != nil {
			_, err = io.Copy(att.Conn, s.stdin)
		}
		_ = att.CloseWrite()
		writeDone <- err
	}()

	var rawErr error
	select {
	case res := <-wait.Result:
		<-readDone
		if rawDone != nil {
			rawErr = <-rawDone
		}
		hr, err := parseResult(last, res.StatusCode)
		if err == nil && rawErr != nil {
			hr.RawErr = rawErr
		}
		return hr, err
	case err := <-wait.Error:
		if runCtx.Err() == nil {
			return nil, fmt.Errorf("wait for service container: %w", err)
		}
	case <-runCtx.Done():
	}
	kctx, cancel := context.WithTimeout(dctx, 10*time.Second)
	_, _ = o.API.ContainerKill(kctx, id, client.ContainerKillOptions{Signal: "SIGINT"})
	cancel()
	select {
	case <-wait.Result:
	case <-wait.Error:
	case <-time.After(o.stopGrace(op)):
	}
	// The consumer of the raw stdout (the Engine's image load) ends before the caller cleans up:
	// otherwise a load still running could tag the image after that.
	att.Close()
	<-readDone
	if rawDone != nil {
		<-rawDone
	}
	return nil, stepEnd(ctx, runCtx)
}

// stopGrace is the time a service container has between SIGINT and its removal.
func (o *Ops) stopGrace(op *restore.Op) time.Duration {
	grace := o.StopGrace
	if grace <= 0 {
		grace = 15 * time.Second
	}
	if op != nil && op.Stopping() {
		grace = min(grace, 3*time.Second)
	}
	return grace
}

func stepEnd(ctx, runCtx context.Context) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if errors.Is(runCtx.Err(), context.DeadlineExceeded) {
		return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "timeout")
	}
	return runCtx.Err()
}

func parseResult(last []byte, status int64) (*HelperResult, error) {
	if len(last) == 0 {
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, fmt.Sprintf("exit_%d", status))
	}
	var r HelperResult
	if err := json.Unmarshal(last, &r); err != nil {
		return nil, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, "result")
	}
	return &r, nil
}

// lineWriter splits a byte stream into lines (bounded: longer lines are dropped).
type lineWriter struct {
	buf  bytes.Buffer
	drop bool
	fn   func([]byte)
}

const maxLine = 16 << 20

func (l *lineWriter) Write(p []byte) (int, error) {
	n := len(p)
	for len(p) > 0 {
		i := bytes.IndexByte(p, '\n')
		chunk := p
		if i >= 0 {
			chunk = p[:i]
		}
		if !l.drop {
			if l.buf.Len()+len(chunk) > maxLine {
				l.drop = true
				l.buf.Reset()
			} else {
				l.buf.Write(chunk)
			}
		}
		if i < 0 {
			break
		}
		if !l.drop && l.buf.Len() > 0 {
			l.fn(l.buf.Bytes())
		}
		l.buf.Reset()
		l.drop = false
		p = p[i+1:]
	}
	return n, nil
}

func (l *lineWriter) flush() {
	if !l.drop && l.buf.Len() > 0 {
		l.fn(l.buf.Bytes())
	}
	l.buf.Reset()
}

// readLine reads the request line of a helper without reading past it: the image frames
// follow on the same stdin.
func readLine(r *bufio.Reader, max int) ([]byte, error) {
	var out []byte
	for {
		chunk, err := r.ReadSlice('\n')
		out = append(out, chunk...)
		if len(out) > max {
			return nil, errors.New("request too large")
		}
		if err == nil {
			return out, nil
		}
		if !errors.Is(err, bufio.ErrBufferFull) {
			return nil, err
		}
	}
}
