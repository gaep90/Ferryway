// Package dockerx talks to the local Docker Engine and checks its health continuously.
//
// Client: github.com/moby/moby/client (pinned in go.mod). It negotiates the API
// version on the first request (client.New docs, v0.6.4) and honours DOCKER_HOST
// and friends through client.FromEnv; the default host is unix:///var/run/docker.sock.
// Negotiation picks the highest version both sides support; the module itself goes down
// to 1.40 (client.MinAPIVersion), Ferryway supports 1.48 (Engine 28.0) and later
// (spikes/stage4 K7, K8: Engine 28.0.4 negotiates 1.48 with this module).
package dockerx

import (
	"context"
	"log/slog"
	"strings"
	"sync"
	"time"

	"github.com/moby/moby/client"
	"github.com/moby/moby/client/pkg/versions"
)

// MinAPIVersion is the lowest Docker API version Ferryway supports (Engine 28.0).
const MinAPIVersion = "1.48"

// APIBelowMinimum reports whether a negotiated API version is older than MinAPIVersion.
func APIBelowMinimum(v string) bool {
	return v != "" && versions.LessThan(v, MinAPIVersion)
}

// CheckInterval is the period of the health check.
const CheckInterval = 15 * time.Second

// checkTimeout bounds one health check.
const checkTimeout = 10 * time.Second

// maxErrorLen bounds the error text reported to the central.
const maxErrorLen = 200

// API is the subset of the Docker client used here (an interface for tests).
type API interface {
	Ping(ctx context.Context, options client.PingOptions) (client.PingResult, error)
	ServerVersion(ctx context.Context, options client.ServerVersionOptions) (client.ServerVersionResult, error)
	Info(ctx context.Context, options client.InfoOptions) (client.SystemInfoResult, error)
	ClientVersion() string
}

// NewClient returns a Docker client configured from the environment.
func NewClient() (*client.Client, error) {
	return client.New(client.FromEnv)
}

// Health is a snapshot of the Docker Engine state.
type Health struct {
	Reachable bool
	// Error is a short reason when not reachable; never contains secrets.
	Error      string
	Version    string // engine version, e.g. 29.1.0
	APIVersion string // API version negotiated by the client
	EngineID   string // "ID" of docker info
	Name       string // host name of the Docker host ("Name" of docker info)
	CheckedAt  time.Time
}

// Monitor checks Docker every CheckInterval and keeps the last result.
type Monitor struct {
	api      API
	log      *slog.Logger
	now      func() time.Time
	interval time.Duration

	mu      sync.RWMutex
	health  Health
	checked chan struct{} // closed after the first check
	once    sync.Once
}

// NewMonitor returns a monitor; call Run to start checking.
func NewMonitor(api API, log *slog.Logger) *Monitor {
	return &Monitor{api: api, log: log, now: time.Now, interval: CheckInterval, checked: make(chan struct{})}
}

// Snapshot returns the last health result.
func (m *Monitor) Snapshot() Health {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.health
}

// WaitFirst blocks until the first check has finished or ctx ends.
func (m *Monitor) WaitFirst(ctx context.Context) Health {
	select {
	case <-m.checked:
	case <-ctx.Done():
	}
	return m.Snapshot()
}

// Run checks Docker now and then every interval until ctx ends.
func (m *Monitor) Run(ctx context.Context) {
	t := time.NewTicker(m.interval)
	defer t.Stop()
	for {
		m.CheckOnce(ctx)
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
	}
}

// CheckOnce runs one health check and stores the result.
func (m *Monitor) CheckOnce(ctx context.Context) Health {
	ctx, cancel := context.WithTimeout(ctx, checkTimeout)
	defer cancel()
	prev := m.Snapshot()
	h := Health{CheckedAt: m.now()}
	if _, err := m.api.Ping(ctx, client.PingOptions{NegotiateAPIVersion: true}); err != nil {
		h.Error = shortError(err)
	} else if v, err := m.api.ServerVersion(ctx, client.ServerVersionOptions{}); err != nil {
		h.Error = shortError(err)
	} else {
		h.Reachable = true
		h.Version = v.Version
		h.APIVersion = m.api.ClientVersion()
		// Engine ID and host name do not change while the engine runs: read them
		// after a (re)connection only. Info is heavier than ping/version.
		if prev.Reachable && prev.EngineID != "" {
			h.EngineID, h.Name = prev.EngineID, prev.Name
		} else if info, err := m.api.Info(ctx, client.InfoOptions{}); err == nil {
			h.EngineID, h.Name = info.Info.ID, info.Info.Name
		} else {
			m.log.Warn("docker info failed", "error", shortError(err))
		}
	}
	if ctx.Err() != nil && !h.Reachable && h.Error == "" {
		h.Error = "docker check timed out"
	}
	m.mu.Lock()
	m.health = h
	m.mu.Unlock()
	m.once.Do(func() { close(m.checked) })

	switch {
	case h.Reachable && !prev.Reachable:
		m.log.Info("docker reachable", "docker_version", h.Version, "api_version", h.APIVersion)
		if APIBelowMinimum(h.APIVersion) {
			m.log.Warn("docker engine older than 28.0 (API below "+MinAPIVersion+"): not supported, inventory may be incomplete",
				"api_version", h.APIVersion)
		}
	case !h.Reachable && (prev.Reachable || prev.CheckedAt.IsZero()):
		m.log.Error("docker not reachable", "error", h.Error)
	case h.Reachable && prev.Version != "" && h.Version != prev.Version:
		m.log.Info("docker version changed", "docker_version", h.Version)
	}
	return h
}

// shortError keeps the first line of err, bounded in length. Docker client
// errors describe the socket and the HTTP status; they carry no credentials
// (the agent never sends any to the engine).
func shortError(err error) string {
	s := err.Error()
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		s = s[:i]
	}
	if len(s) > maxErrorLen {
		s = s[:maxErrorLen] + "..."
	}
	return s
}
