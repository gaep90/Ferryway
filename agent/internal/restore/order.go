package restore

import (
	"slices"
	"strings"

	"ferryway/agent/internal/inventory"
)

// Compose depends_on conditions (Compose specification); the namespace and volumes_from
// edges use condStarted.
const (
	condStarted   = "service_started"
	condHealthy   = "service_healthy"
	condCompleted = "service_completed_successfully"
)

// dependency is one edge: the container waits for target until cond holds.
type dependency struct {
	target string
	cond   string
}

// condRank orders conditions by strength: the strongest wins when an edge repeats.
func condRank(c string) int {
	switch c {
	case condCompleted:
		return 2
	case condHealthy:
		return 1
	}
	return 0
}

// completedServices returns the services another container waits for with
// service_completed_successfully: run-once services, done when they exit with code 0.
func completedServices(d *Description) map[string]bool {
	out := map[string]bool{}
	for _, c := range d.Containers {
		for _, dep := range inventory.ParseDependsOn(c.Config.Labels[inventory.LabelDependsOn]) {
			if dep.GetCondition() == condCompleted {
				out[dep.GetService()] = true
			}
		}
	}
	return out
}

// dependencies returns, per container of the description, the containers it needs:
// Compose depends_on (every container of the named service; spikes/stage4 K1 and K6: the
// Engine does not enforce it), and container:<name> network, pid and ipc modes plus
// volumes_from (the Engine needs them at create or start).
func dependencies(d *Description) map[string][]dependency {
	byService := map[string][]string{}
	names := map[string]bool{}
	for _, c := range d.Containers {
		names[c.Name] = true
		if s := c.Config.Labels[inventory.LabelService]; s != "" {
			byService[s] = append(byService[s], c.Name)
		}
	}
	deps := map[string][]dependency{}
	add := func(from, to, cond string) {
		if to == from || !names[to] {
			return
		}
		if cond != condHealthy && cond != condCompleted {
			cond = condStarted
		}
		for i, x := range deps[from] {
			if x.target == to {
				if condRank(cond) > condRank(x.cond) {
					deps[from][i].cond = cond
				}
				return
			}
		}
		deps[from] = append(deps[from], dependency{target: to, cond: cond})
	}
	for _, c := range d.Containers {
		for _, dep := range inventory.ParseDependsOn(c.Config.Labels[inventory.LabelDependsOn]) {
			for _, t := range byService[dep.GetService()] {
				add(c.Name, t, dep.GetCondition())
			}
		}
		hc := c.HostConfig
		for _, mode := range []string{string(hc.NetworkMode), string(hc.PidMode), string(hc.IpcMode)} {
			if t, ok := strings.CutPrefix(mode, "container:"); ok {
				add(c.Name, t, condStarted)
			}
		}
		for _, vf := range hc.VolumesFrom {
			t, _, _ := strings.Cut(vf, ":")
			add(c.Name, t, condStarted)
		}
	}
	return deps
}

// startOrder sorts the containers so each comes after what it needs; ties and cycles
// fall back to the name order (stage 6 design: a cycle gives a warning, then the rest).
func startOrder(d *Description, deps map[string][]dependency) (order []string, cycle bool) {
	var names []string
	for _, c := range d.Containers {
		names = append(names, c.Name)
	}
	slices.Sort(names)
	done := map[string]bool{}
	for len(order) < len(names) {
		progressed := false
		for _, n := range names {
			if done[n] {
				continue
			}
			ready := true
			for _, dep := range deps[n] {
				if !done[dep.target] {
					ready = false
					break
				}
			}
			if ready {
				done[n] = true
				order = append(order, n)
				progressed = true
			}
		}
		if !progressed {
			cycle = true
			for _, n := range names {
				if !done[n] {
					done[n] = true
					order = append(order, n)
					break
				}
			}
		}
	}
	return order, cycle
}
