// Package svc runs short-lived service containers from the agent's own image:
// no network, no Docker socket, read-only root filesystem, every capability
// dropped except those the caller asks for, no-new-privileges, no log driver,
// labelled io.ferryway.component=service. The request goes in on stdin and one
// document comes back on stdout; the container is removed afterwards.
//
// Engine behaviour relied on (stage 4 design D4, K4, K12, tested on Engine 29.10):
// output reaches an attached client with the "none" log driver; a bind in
// HostConfig.Mounts whose source is missing fails the create with "bind source
// path does not exist: <path>" instead of creating the path (also checked by hand
// at API 1.48 and 1.57 while writing this package).
//
// Seccomp: Docker's default profile allows open_by_handle_at whenever the
// container holds CAP_DAC_READ_SEARCH (github.com/moby/profiles/seccomp
// DefaultProfile: rule with Includes.Caps CAP_DAC_READ_SEARCH), and that call
// opens any inode of a filesystem that backs a bind mount, outside the mounted
// directory. A custom profile replaces the default one
// (https://docs.docker.com/engine/security/seccomp/), so the service container
// gets Docker's own default profile, from the pinned module, with
// open_by_handle_at and name_to_handle_at removed (they then fail with EPERM,
// the profile's default errno). The integration test checks both outcomes.
package svc

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"
	"github.com/moby/profiles/seccomp"
)

// LabelFerryway is the label carried by every Ferryway container.
const LabelFerryway = "io.ferryway.component"

// API is the subset of the Docker client used to run a service container.
type API interface {
	ContainerCreate(ctx context.Context, options client.ContainerCreateOptions) (client.ContainerCreateResult, error)
	ContainerAttach(ctx context.Context, id string, options client.ContainerAttachOptions) (client.ContainerAttachResult, error)
	ContainerStart(ctx context.Context, id string, options client.ContainerStartOptions) (client.ContainerStartResult, error)
	ContainerWait(ctx context.Context, id string, options client.ContainerWaitOptions) client.ContainerWaitResult
	ContainerRemove(ctx context.Context, id string, options client.ContainerRemoveOptions) (client.ContainerRemoveResult, error)
}

// Bind is a host directory mounted at the same absolute path.
type Bind struct {
	Path     string
	ReadOnly bool
}

// Spec describes one run.
type Spec struct {
	Name      string   // container name
	Image     string   // the agent's own image ID
	Cmd       []string // entrypoint and arguments
	Binds     []Bind
	CapAdd    []string
	Stdin     []byte
	MaxStdout int           // bytes; over it the run fails
	Timeout   time.Duration // whole run, removal excluded

	// dockerSeccomp keeps Docker's default seccomp profile (integration test only:
	// the control run that shows the removed calls are otherwise allowed).
	dockerSeccomp bool
}

// Resource limits of a service container: generous for the Compose binary (a Go
// program) reading a project, small enough to contain a runaway.
const (
	MemoryLimitBytes = 512 << 20
	PidsLimit        = 256
)

// blockedSyscalls are removed from Docker's default seccomp profile.
var blockedSyscalls = []string{"open_by_handle_at", "name_to_handle_at"}

var (
	profileOnce sync.Once
	profileJSON string
	profileErr  error
)

// SeccompProfile returns Docker's default seccomp profile (pinned module) without
// blockedSyscalls, as the JSON text the Engine takes in SecurityOpt "seccomp=".
func SeccompProfile() (string, error) {
	profileOnce.Do(func() {
		p := seccomp.DefaultProfile()
		kept := p.Syscalls[:0]
		for _, sc := range p.Syscalls {
			sc.Names = slices.DeleteFunc(slices.Clone(sc.Names), func(n string) bool { return slices.Contains(blockedSyscalls, n) })
			if len(sc.Names) > 0 || sc.Name != "" {
				kept = append(kept, sc)
			}
		}
		p.Syscalls = kept
		b, err := json.Marshal(p)
		profileJSON, profileErr = string(b), err
	})
	return profileJSON, profileErr
}

// MissingBindError reports a bind whose host path does not exist.
type MissingBindError struct{ Path string }

func (e *MissingBindError) Error() string { return "bind source path does not exist: " + e.Path }

// ErrOutputTooLarge is returned when stdout exceeds Spec.MaxStdout.
var ErrOutputTooLarge = errors.New("service container output too large")

const missingBindMarker = "bind source path does not exist: "

// Runner runs service containers.
type Runner struct {
	API API
}

// ContainerConfig builds the create options of a spec (exported for tests).
func ContainerConfig(s Spec) (client.ContainerCreateOptions, error) {
	securityOpt := []string{"no-new-privileges"}
	if !s.dockerSeccomp {
		profile, err := SeccompProfile()
		if err != nil {
			return client.ContainerCreateOptions{}, fmt.Errorf("seccomp profile: %w", err)
		}
		securityOpt = append(securityOpt, "seccomp="+profile)
	}
	pids := int64(PidsLimit)
	mounts := make([]mount.Mount, 0, len(s.Binds))
	for _, b := range s.Binds {
		mounts = append(mounts, mount.Mount{Type: mount.TypeBind, Source: b.Path, Target: b.Path, ReadOnly: b.ReadOnly})
	}
	return client.ContainerCreateOptions{
		Name: s.Name,
		Config: &container.Config{
			Image:        s.Image,
			Entrypoint:   s.Cmd,
			Cmd:          []string{},
			Labels:       map[string]string{LabelFerryway: "service"},
			AttachStdin:  true,
			AttachStdout: true,
			OpenStdin:    true,
			StdinOnce:    true,
		},
		HostConfig: &container.HostConfig{
			NetworkMode:    "none",
			ReadonlyRootfs: true,
			CapDrop:        []string{"ALL"},
			CapAdd:         s.CapAdd,
			SecurityOpt:    securityOpt,
			// /state is the image's VOLUME: a tmpfs there avoids an anonymous volume.
			Tmpfs:         map[string]string{"/tmp": "rw,nosuid,nodev,noexec,size=16m", "/state": "rw,nosuid,nodev,noexec,size=1m"},
			LogConfig:     container.LogConfig{Type: "none"},
			RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyDisabled},
			Mounts:        mounts,
			Resources:     container.Resources{Memory: MemoryLimitBytes, PidsLimit: &pids},
		},
	}, nil
}

// Run creates, starts and removes one service container and returns its stdout.
func (r *Runner) Run(ctx context.Context, s Spec) ([]byte, error) {
	if s.Timeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, s.Timeout)
		defer cancel()
	}
	opts, err := ContainerConfig(s)
	if err != nil {
		return nil, err
	}
	created, err := r.API.ContainerCreate(ctx, opts)
	if err != nil {
		if p, ok := missingBindPath(err, s.Binds); ok {
			return nil, &MissingBindError{Path: p}
		}
		return nil, fmt.Errorf("create service container: %w", err)
	}
	id := created.ID
	defer func() {
		rctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		_, _ = r.API.ContainerRemove(rctx, id, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
	}()

	att, err := r.API.ContainerAttach(ctx, id, client.ContainerAttachOptions{Stream: true, Stdin: true, Stdout: true})
	if err != nil {
		return nil, fmt.Errorf("attach service container: %w", err)
	}
	defer att.Close()

	type readOut struct {
		b   []byte
		err error
	}
	done := make(chan readOut, 1)
	go func() {
		lw := &limitedBuffer{max: s.MaxStdout}
		_, err := stdcopy.StdCopy(lw, io.Discard, att.Reader)
		done <- readOut{lw.buf.Bytes(), err}
	}()

	// Wait registered before start so the exit cannot be missed (next-exit).
	wait := r.API.ContainerWait(ctx, id, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	drainWait := func() {
		go func() {
			select {
			case <-wait.Result:
			case <-wait.Error:
			}
		}()
	}

	if _, err := r.API.ContainerStart(ctx, id, client.ContainerStartOptions{}); err != nil {
		drainWait()
		return nil, fmt.Errorf("start service container: %w", err)
	}
	if _, err := att.Conn.Write(s.Stdin); err != nil {
		drainWait()
		return nil, fmt.Errorf("write to service container: %w", err)
	}
	if err := att.CloseWrite(); err != nil {
		drainWait()
		return nil, fmt.Errorf("close service container input: %w", err)
	}

	var out readOut
	select {
	case out = <-done:
	case <-ctx.Done():
		att.Close()
		<-done
		drainWait()
		return nil, fmt.Errorf("service container: %w", ctx.Err())
	}
	if out.err != nil {
		drainWait()
		if errors.Is(out.err, ErrOutputTooLarge) {
			return nil, ErrOutputTooLarge
		}
		return nil, fmt.Errorf("read service container output: %w", out.err)
	}
	select {
	case res := <-wait.Result:
		if res.Error != nil && res.Error.Message != "" {
			return nil, errors.New("service container wait failed")
		}
		if res.StatusCode != 0 {
			return nil, fmt.Errorf("service container exited with status %d", res.StatusCode)
		}
	case err := <-wait.Error:
		return nil, fmt.Errorf("wait for service container: %w", err)
	case <-ctx.Done():
		drainWait()
		return nil, fmt.Errorf("service container: %w", ctx.Err())
	}
	return out.b, nil
}

// missingBindPath extracts the missing path from the engine's create error and
// checks it is one of the spec's binds (only those are trusted).
func missingBindPath(err error, binds []Bind) (string, bool) {
	msg := err.Error()
	i := strings.Index(msg, missingBindMarker)
	if i < 0 {
		return "", false
	}
	rest := msg[i+len(missingBindMarker):]
	for _, b := range binds {
		if rest == b.Path || strings.HasPrefix(rest, b.Path+"\n") || strings.HasPrefix(rest, b.Path+"\"") {
			return b.Path, true
		}
	}
	return "", false
}

type limitedBuffer struct {
	buf bytes.Buffer
	max int
}

func (l *limitedBuffer) Write(p []byte) (int, error) {
	if l.max > 0 && l.buf.Len()+len(p) > l.max {
		return 0, ErrOutputTooLarge
	}
	return l.buf.Write(p)
}
