package backup

import (
	"context"
	"io"
)

// Engine is the Docker access the backup needs (an interface for tests; the
// real one is DockerEngine).
type Engine interface {
	// Inspect reads the state of a container (by id or name).
	Inspect(ctx context.Context, id string) (ContainerStatus, error)
	// Stop sends POST /containers/{id}/stop without "t", so the container's own
	// StopTimeout and StopSignal apply (B1). An already stopped container is not an error.
	Stop(ctx context.Context, id string) error
	// Start starts a container. An already running container is not an error.
	Start(ctx context.Context, id string) error
	// DockerRootDir is "DockerRootDir" of docker info (system path list).
	DockerRootDir(ctx context.Context) (string, error)
	// RunService creates and starts a service container, writes stdin and
	// closes it. The streams end when the container exits.
	RunService(ctx context.Context, spec ServiceSpec) (Service, error)
	// ListServices returns the service containers whose name starts with prefix.
	ListServices(ctx context.Context, prefix string) ([]ServiceRef, error)
	// Signal sends a signal to a container ("SIGINT", "SIGKILL").
	Signal(ctx context.Context, id, signal string) error
	// WaitExit waits until the container is not running and returns its exit code.
	WaitExit(ctx context.Context, id string) (int, error)
	// Remove force-removes a container and its anonymous volumes.
	Remove(ctx context.Context, id string) error
	// VolumeInfo inspects a named volume (kind and bind-backed directory only).
	VolumeInfo(ctx context.Context, name string) (VolumeInfo, error)
}

// Mount is one read-only mount of the service container.
type Mount struct {
	Volume bool   // named volume (Source = name) or bind (Source = host path)
	Source string // volume name or absolute host path
	Target string
}

// ServiceSpec describes a service container run (B3, stage 0 E1).
type ServiceSpec struct {
	Name        string
	OperationID string
	Image       string
	Cmd         []string // entrypoint and arguments; never a secret
	Mounts      []Mount  // read-only
	Networks    []string
	Stdin       []byte // secrets: written on stdin, never on the command line or in the environment
}

// Service is a running service container.
type Service interface {
	ID() string
	Stdout() io.Reader
	Stderr() io.Reader
	// Done receives the exit code once (-1 when the wait failed).
	Done() <-chan int
}

// ServiceRef is a service container found by ListServices.
type ServiceRef struct {
	ID      string
	Name    string
	Running bool
}
