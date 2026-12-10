package restore

import (
	"slices"
	"strings"

	"ferryway/agent/internal/inventory"
)

// dependency is one edge: the container waits for target (healthy when health is set).
type dependency struct {
	target  string
	healthy bool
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
	add := func(from, to string, healthy bool) {
		if to == from || !names[to] {
			return
		}
		for i, x := range deps[from] {
			if x.target == to {
				deps[from][i].healthy = x.healthy || healthy
				return
			}
		}
		deps[from] = append(deps[from], dependency{target: to, healthy: healthy})
	}
	for _, c := range d.Containers {
		for _, dep := range inventory.ParseDependsOn(c.Config.Labels[inventory.LabelDependsOn]) {
			for _, t := range byService[dep.GetService()] {
				add(c.Name, t, dep.GetCondition() == "service_healthy")
			}
		}
		hc := c.HostConfig
		for _, mode := range []string{string(hc.NetworkMode), string(hc.PidMode), string(hc.IpcMode)} {
			if t, ok := strings.CutPrefix(mode, "container:"); ok {
				add(c.Name, t, false)
			}
		}
		for _, vf := range hc.VolumesFrom {
			t, _, _ := strings.Cut(vf, ":")
			add(c.Name, t, false)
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
