package backup

import (
	"context"
	"time"
)

// ContainerStatus is what the health rule reads from an inspect.
type ContainerStatus struct {
	ID           string
	Name         string
	Status       string // State.Status
	Running      bool
	Restarting   bool
	Health       string // "" (no healthcheck) | starting | healthy | unhealthy
	RestartCount int
	StartedAt    time.Time
	// LastHealthOutput is the output of the last health check, at most 256 bytes.
	LastHealthOutput string
}

// MaxHealthOutput bounds LastHealthOutput.
const MaxHealthOutput = 256

// runningNow is the "running" condition of a dependency (B1: anything but
// service_healthy waits for running).
func (s ContainerStatus) runningNow() bool {
	return s.Status == "running" && s.Running && !s.Restarting
}

// instantUp is the health rule without the stability window (B2):
// running, not restarting, and healthy when a healthcheck exists.
func (s ContainerStatus) instantUp() bool {
	return s.runningNow() && (s.Health == "" || s.Health == "healthy")
}

// Clock abstracts time for tests.
type Clock interface {
	Now() time.Time
	// After returns a channel that receives once d has passed.
	After(d time.Duration) <-chan time.Time
}

type realClock struct{}

// SystemClock is the real clock (for the users of LogBook outside this package).
var SystemClock Clock = realClock{}

func (realClock) Now() time.Time                         { return time.Now() }
func (realClock) After(d time.Duration) <-chan time.Time { return time.After(d) }

// Inspector reads the state of one container.
type Inspector func(ctx context.Context, id string) (ContainerStatus, error)

// HealthWaiter waits until containers are up (B2): running, not restarting,
// healthy when they have a healthcheck, and RestartCount and StartedAt
// unchanged for the stability window. It polls every Poll. A container that is
// "unhealthy" is not failed at once: it can turn healthy again (B2).
type HealthWaiter struct {
	Inspect Inspector
	Clock   Clock
	Poll    time.Duration // 1 s
	Window  time.Duration // 10 s
}

type stable struct {
	since        time.Time
	restartCount int
	startedAt    time.Time
	ok           bool
}

// WaitUp waits until every id is up or until deadline. It returns the last
// status of each id and whether all are up. ctx ends the wait early (the
// caller passes a context that is never cancelled by the operation's cancel).
func (h *HealthWaiter) WaitUp(ctx context.Context, ids []string, deadline time.Time) (map[string]ContainerStatus, bool) {
	last, up, _ := h.WaitUpAt(ctx, ids, deadline)
	return last, up
}

// WaitUpAt is WaitUp that also returns, when all are up, the time from which
// they all were (the start of the stability window that confirmed it).
func (h *HealthWaiter) WaitUpAt(ctx context.Context, ids []string, deadline time.Time) (map[string]ContainerStatus, bool, time.Time) {
	last := map[string]ContainerStatus{}
	track := map[string]*stable{}
	for {
		now := h.Clock.Now()
		all := true
		for _, id := range ids {
			st, err := h.Inspect(ctx, id)
			if err != nil {
				st = ContainerStatus{ID: id, Status: "unknown"}
			}
			last[id] = st
			t := track[id]
			if !st.instantUp() {
				delete(track, id)
				all = false
				continue
			}
			if t == nil || t.restartCount != st.RestartCount || !t.startedAt.Equal(st.StartedAt) {
				track[id] = &stable{since: now, restartCount: st.RestartCount, startedAt: st.StartedAt}
				t = track[id]
			}
			if now.Sub(t.since) < h.Window {
				all = false
			}
		}
		if all {
			var upAt time.Time
			for _, t := range track {
				if t.since.After(upAt) {
					upAt = t.since
				}
			}
			if upAt.IsZero() {
				upAt = now // no container to wait for
			}
			return last, true, upAt
		}
		if !now.Before(deadline) {
			return last, false, time.Time{}
		}
		wait := min(h.Poll, deadline.Sub(now))
		select {
		case <-ctx.Done():
			return last, false, time.Time{}
		case <-h.Clock.After(wait):
		}
	}
}

// WaitCondition waits until one dependency meets want (WantRunning or WantHealthy),
// without the stability window, or until deadline.
func (h *HealthWaiter) WaitCondition(ctx context.Context, id, want string, deadline time.Time) (ContainerStatus, bool) {
	for {
		st, err := h.Inspect(ctx, id)
		if err == nil {
			if want == WantHealthy && st.instantUp() && st.Health != "" {
				return st, true
			}
			if want == WantHealthy && st.Health == "" && st.runningNow() {
				return st, true // no healthcheck: running is the best available
			}
			if want == WantRunning && st.runningNow() {
				return st, true
			}
		}
		now := h.Clock.Now()
		if !now.Before(deadline) {
			return st, false
		}
		select {
		case <-ctx.Done():
			return st, false
		case <-h.Clock.After(min(h.Poll, deadline.Sub(now))):
		}
	}
}
