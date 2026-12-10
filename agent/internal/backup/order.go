// Package backup runs the stage 6 backup operation on the node: validation of
// the typed parameters against the live Docker state, a local journal, stop in
// reverse dependency order, a copy by restic in a service container, the
// guaranteed restart with a health wait, numbered logs and the result.
//
// Behaviour sources: docs/dev/stage6-design.md and the checks in spikes/stage6
// (B1 order, B2 health, B3 restic, B5 journal, B6 downtime limit), plus
// spikes/stage0 E1 (secrets through stdin into a tmpfs).
package backup

import (
	"slices"
	"strings"
	"time"
)

// Member is one container of the stack, as the order needs it.
type Member struct {
	ID        string
	Name      string
	Service   string // Compose service label, "" for a single container
	Running   bool
	StartedAt time.Time
	// DependsOn is the parsed com.docker.compose.depends_on label.
	DependsOn []Dependency
	// NetworkTarget is the target of HostConfig.NetworkMode "container:<id or name>", "" otherwise.
	NetworkTarget string
}

// Dependency is one depends_on entry.
type Dependency struct {
	Service   string
	Condition string // service_started | service_healthy | service_completed_successfully
}

// Condition a dependency must meet before a dependant starts.
const (
	WantRunning = "running"
	WantHealthy = "healthy"
)

// Wait is one dependency to check before starting a container.
type Wait struct {
	ID   string
	Want string // WantRunning | WantHealthy
}

// Order is the computed stop and start order (B1).
type Order struct {
	Start      []string          // container ids
	Stop       []string          // exact reverse of Start
	Waits      map[string][]Wait // per container id, dependencies to check before its start
	NotRunning []string          // ids left alone: they were not running before the operation
	Warnings   []string
}

// ComputeOrder applies the B1 rules (reference spikes/stage6/order.py):
//   - only containers running now take part; dependencies on the others are ignored;
//   - edges from depends_on (every container of a scaled service) and from the
//     network namespace target (Compose also records "service:x" as a depends_on entry);
//   - start order is topological, ties broken by StartedAt (oldest first), then name;
//     the stop order is its exact reverse;
//   - a cycle gives a warning and the remaining containers follow StartedAt.
func ComputeOrder(members []Member) Order {
	o := Order{Waits: map[string][]Wait{}}
	byID := map[string]*Member{}
	byName := map[string]*Member{}
	bySvc := map[string][]string{}
	var running []*Member
	for i := range members {
		m := &members[i]
		byID[m.ID] = m
		byName[m.Name] = m
		if !m.Running {
			o.NotRunning = append(o.NotRunning, m.ID)
			continue
		}
		running = append(running, m)
		if m.Service != "" {
			bySvc[m.Service] = append(bySvc[m.Service], m.ID)
		}
	}
	deps := map[string]map[string]string{} // id -> dep id -> want
	for _, m := range running {
		d := map[string]string{}
		for _, dep := range m.DependsOn {
			want := WantRunning
			if dep.Condition == "service_healthy" {
				want = WantHealthy
			}
			for _, id := range bySvc[dep.Service] {
				if id == m.ID {
					continue
				}
				if d[id] != WantHealthy {
					d[id] = want
				}
			}
		}
		if t := m.NetworkTarget; t != "" {
			target := byID[t]
			if target == nil {
				target = byName[t]
			}
			if target == nil {
				for id, c := range byID { // short id
					if len(t) >= 12 && strings.HasPrefix(id, t) {
						target = c
					}
				}
			}
			if target != nil && target.Running && target.ID != m.ID && d[target.ID] == "" {
				d[target.ID] = WantRunning
			}
		}
		deps[m.ID] = d
	}
	left := map[string]bool{}
	for _, m := range running {
		left[m.ID] = true
	}
	less := func(a, b string) int {
		ma, mb := byID[a], byID[b]
		if c := ma.StartedAt.Compare(mb.StartedAt); c != 0 {
			return c
		}
		return strings.Compare(ma.Name, mb.Name)
	}
	cycleWarned := false
	for len(left) > 0 {
		var ready []string
		for id := range left {
			blocked := false
			for d := range deps[id] {
				if left[d] {
					blocked = true
					break
				}
			}
			if !blocked {
				ready = append(ready, id)
			}
		}
		if len(ready) == 0 {
			if !cycleWarned {
				var names []string
				for id := range left {
					names = append(names, byID[id].Name)
				}
				slices.Sort(names)
				o.Warnings = append(o.Warnings, "dependency_cycle:"+strings.Join(names, ","))
				cycleWarned = true
			}
			for id := range left {
				ready = append(ready, id)
			}
		}
		slices.SortFunc(ready, less)
		next := ready[0]
		o.Start = append(o.Start, next)
		delete(left, next)
	}
	o.Stop = slices.Clone(o.Start)
	slices.Reverse(o.Stop)
	for _, id := range o.Start {
		var ws []Wait
		for d, want := range deps[id] {
			ws = append(ws, Wait{ID: d, Want: want})
		}
		slices.SortFunc(ws, func(a, b Wait) int { return strings.Compare(a.ID, b.ID) })
		if len(ws) > 0 {
			o.Waits[id] = ws
		}
	}
	slices.Sort(o.NotRunning)
	return o
}
