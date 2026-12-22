package migration

import (
	"context"
	"encoding/json"
	"maps"
	"slices"
	"strings"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// stack.remove (P8, owner question 35): the only destructive phase 2 operation.
//
//   - With a key: the stack must be held by hold_operation_id (an active RELOCATE hold) with
//     nothing of it running. The hold's containers are removed (anonymous volumes kept: no
//     "-v"), then each listed volume that belongs to the stack (its Compose project label,
//     mounted by a container of the hold, or labelled with this migration; never one with
//     another project's label) and that no other container uses, then the project's own
//     networks no container uses. The hold is pruned at the end. The hold recorded the volumes
//     when it stopped the stack: its containers may be gone already (Portainer deletes a stack
//     with its containers, before this operation).
//   - Without a key (leftovers of a cancelled or failed pre-copy): only listed volumes
//     labelled io.ferryway.migration=<migration_id> that no container uses, and listed
//     networks this agent created (restore.Executor.CreatedNetwork) that no container uses.
//
// Never images, bind folders, external networks or predefined networks, nor anything of
// another stack. "Uses" counts stopped containers too: the Engine lists only running ones in
// a network and lets the network of a stopped container go, which then no longer starts.
//
// The list of objects is journaled before the first removal, then each removal. A repeat
// (another operation id: the agent was killed half-way, or the result was lost) reads that
// plan: a volume known only by the mounts of containers that are gone still counts as the
// stack's, and an object already removed that exists again was made since and stays. Once the
// plan is written a cancel or the time limit no longer cuts the removal. An object the Engine
// refuses to remove ("remove_failed") does not stop the others, but the operation then fails: the
// old data is still there, and the central must offer the clean-up again.

// Reasons of a kept object.
const (
	keptInUse       = "in_use_outside"
	keptOutside     = "outside_stack"
	keptAttached    = "attached"
	keptNotLabelled = "not_labelled"
	keptNotHeld     = "not_held"
	keptFailed      = "remove_failed"
)

func validateRemove(op *agentv1.Operation) error {
	p := op.GetStackRemove()
	if p == nil {
		return invalid("stack.remove parameters missing")
	}
	if len(p.GetVolumes()) > maxNames || len(p.GetNetworks()) > 100 || len(p.GetStackId()) > 128 {
		return invalid("too many items")
	}
	for _, n := range append(slices.Clone(p.GetVolumes()), p.GetNetworks()...) {
		if !restore.ObjectNamePattern.MatchString(n) {
			return invalid("invalid name")
		}
	}
	if m := p.GetMigrationId(); m != "" && !ownIDPattern.MatchString(m) {
		return invalid("invalid migration id")
	}
	if p.GetStackKey() == "" {
		if p.GetHoldOperationId() != "" || p.GetRemoveProjectNetworks() {
			return invalid("leftovers take no hold and no project")
		}
		if len(p.GetVolumes()) > 0 && p.GetMigrationId() == "" {
			return invalid("leftover volumes need the migration id")
		}
		return nil
	}
	if !restore.StackKeyPattern.MatchString(p.GetStackKey()) || !backup.ValidID(p.GetHoldOperationId()) {
		return invalid("a stack needs its key and the hold operation id")
	}
	return nil
}

type removePlan struct {
	StackKey   string   `json:"stack_key,omitempty"`
	Hold       string   `json:"hold,omitempty"`
	Containers []string `json:"containers,omitempty"`
	Volumes    []string `json:"volumes,omitempty"`
	Networks   []string `json:"networks,omitempty"`
	Mounted    []string `json:"mounted,omitempty"` // volumes the hold's containers mount
	Done       []string `json:"done,omitempty"`    // "<kind>:<name>" removed so far
}

func runRemove(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
	params := p.GetStackRemove()
	res := &agentv1.StackRemoveResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackRemove{StackRemove: res}}
	op.Progress("check", -1)
	all, err := o.allContainers(ctx)
	if err != nil {
		return out, err
	}
	key := params.GetStackKey()
	kind, project, _ := strings.Cut(key, ":")
	if kind != "compose" {
		project = ""
	}
	held := map[string]bool{} // container ids of the hold
	stackVolumes := map[string]bool{}
	doneBefore := map[string]bool{} // removed by an earlier run for the same hold
	var members []restore.HoldMember
	prune := false
	if key != "" {
		info, state, by, ok := o.R.HoldRecord(key, params.GetHoldOperationId())
		switch {
		case !ok:
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HOLD_MISSING, params.GetHoldOperationId())
		case state == "held":
			prune = true
		case state == "released" && by == "pruned":
			// A repeat: the first run pruned the hold once its containers were gone.
		default:
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HOLD_MISSING, params.GetHoldOperationId())
		}
		members = info.Containers
		for _, v := range info.Volumes {
			stackVolumes[v] = true
		}
		for _, m := range members {
			held[m.ID] = true
		}
		for _, c := range all {
			mine := held[c.ID] || inProject(c, project) || kind == "container" && ctrName(c) == strings.TrimPrefix(key, "container:")
			if !mine {
				continue
			}
			if running(c) {
				return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_RUNNING, ctrName(c))
			}
			if held[c.ID] {
				for _, m := range c.Mounts {
					if m.Type == mount.TypeVolume && m.Name != "" {
						stackVolumes[m.Name] = true
					}
				}
			}
		}
		for _, b := range op.PriorPlans(TypeStackRemove) {
			var pp removePlan
			if json.Unmarshal(b, &pp) != nil || pp.StackKey != key || pp.Hold != params.GetHoldOperationId() {
				continue
			}
			for _, v := range pp.Mounted {
				stackVolumes[v] = true
			}
			for _, d := range pp.Done {
				doneBefore[d] = true
			}
		}
	}

	// The networks: the listed ones, plus the project's own when asked.
	nets := slices.Clone(params.GetNetworks())
	if params.GetRemoveProjectNetworks() && project != "" {
		list, err := o.API.NetworkList(ctx, client.NetworkListOptions{})
		if err != nil {
			return out, dockerFail("network_list", err)
		}
		for _, n := range list.Items {
			if n.Labels[inventory.LabelProject] == project && !slices.Contains(nets, n.Name) {
				nets = append(nets, n.Name)
			}
		}
	}
	slices.Sort(nets)
	plan := removePlan{StackKey: key, Hold: params.GetHoldOperationId(), Volumes: params.GetVolumes(), Networks: nets,
		Mounted: slices.Sorted(maps.Keys(stackVolumes)), Done: slices.Sorted(maps.Keys(doneBefore))}
	for _, m := range members {
		plan.Containers = append(plan.Containers, m.Name)
	}
	if err := ctx.Err(); err != nil {
		return out, err // cancelled in time: nothing removed
	}
	b, _ := json.Marshal(plan)
	if err := op.SavePlan(b); err != nil {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_JOURNAL, "")
	}
	var refused []string
	add := func(kind, name string, state agentv1.RemovedState, reason string) {
		if reason == keptFailed {
			refused = append(refused, kind+" "+name)
		}
		res.Objects = append(res.Objects, &agentv1.RemovedObject{Kind: kind, Name: name, State: state, Reason: reason})
		if state == agentv1.RemovedState_REMOVED_STATE_REMOVED && kind != "container" {
			plan.Done = append(plan.Done, kind+":"+name)
			b, _ := json.Marshal(plan)
			if err := op.SavePlan(b); err != nil {
				op.Logf(agentv1.LogLevel_LOG_LEVEL_WARN, "removal of %s %s not journaled", kind, name)
			}
		}
	}
	// A removal started is not cut half-way: from here nothing follows the operation's context.
	dctx, cancel := boundCtx(context.WithoutCancel(ctx), maxRemove)
	defer cancel()

	// 1. Containers of the hold; any other container of the project is left (not held).
	op.Progress("containers", -1)
	removed := map[string]bool{}
	for _, m := range members {
		_, err := o.API.ContainerRemove(dctx, m.ID, client.ContainerRemoveOptions{})
		switch {
		case err == nil:
			removed[m.ID] = true
			add("container", m.Name, agentv1.RemovedState_REMOVED_STATE_REMOVED, "")
			op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "removed container %s", m.Name)
		case cerrdefs.IsNotFound(err):
			removed[m.ID] = true
			add("container", m.Name, agentv1.RemovedState_REMOVED_STATE_ALREADY_GONE, "")
		default:
			add("container", m.Name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptFailed)
			op.Logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "could not remove container %s: %s", m.Name, errClass(err))
		}
	}
	for _, c := range all {
		if !held[c.ID] && key != "" && inProject(c, project) {
			add("container", ctrName(c), agentv1.RemovedState_REMOVED_STATE_KEPT, keptNotHeld)
		}
	}
	remaining := func() []container.InspectResponse {
		var outC []container.InspectResponse
		for _, c := range all {
			if !removed[c.ID] {
				outC = append(outC, c)
			}
		}
		return outC
	}()

	// 2. Volumes.
	op.Progress("volumes", -1)
	for _, v := range params.GetVolumes() {
		cur, err := o.API.VolumeInspect(dctx, v, client.VolumeInspectOptions{})
		if cerrdefs.IsNotFound(err) {
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_ALREADY_GONE, "")
			continue
		}
		if err != nil {
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_KEPT, keptFailed)
			continue
		}
		labels := cur.Volume.Labels
		ownLabel := params.GetMigrationId() != "" && labels[LabelMigration] == params.GetMigrationId()
		belongs := ownLabel
		if key != "" {
			// The volume of another project mounted here (Compose "external: true") is that
			// project's, also when no container uses it now.
			owner := labels[inventory.LabelProject]
			belongs = belongs || project != "" && owner == project || stackVolumes[v] && owner == ""
			belongs = belongs && !doneBefore["volume:"+v]
		}
		if !belongs {
			reason := keptOutside
			if key == "" {
				reason = keptNotLabelled
			}
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_KEPT, reason)
			continue
		}
		if user := volumeUser(remaining, v); user != "" {
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_KEPT, keptInUse)
			continue
		}
		_, err = o.API.VolumeRemove(dctx, v, client.VolumeRemoveOptions{})
		switch {
		case err == nil:
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_REMOVED, "")
			op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "removed volume %s", v)
		case cerrdefs.IsNotFound(err):
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_ALREADY_GONE, "")
		case cerrdefs.IsConflict(err):
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_KEPT, keptInUse)
		default:
			add("volume", v, agentv1.RemovedState_REMOVED_STATE_KEPT, keptFailed)
		}
	}

	// 3. Networks.
	op.Progress("networks", -1)
	for _, name := range nets {
		if predefinedNetworks[name] {
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptOutside)
			continue
		}
		n, err := o.API.NetworkInspect(dctx, name, client.NetworkInspectOptions{})
		// The Engine also resolves a name as the start of a network's id: that is another network.
		if cerrdefs.IsNotFound(err) || err == nil && n.Network.Name != name {
			add("network", name, agentv1.RemovedState_REMOVED_STATE_ALREADY_GONE, "")
			continue
		}
		if err != nil {
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptFailed)
			continue
		}
		// With a key only the project's own networks: an external network stays (P27).
		if key != "" && (project == "" || n.Network.Labels[inventory.LabelProject] != project || doneBefore["network:"+name]) {
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptOutside)
			continue
		}
		// Without a key only a network this agent created.
		if key == "" && !o.R.CreatedNetwork(n.Network.ID) {
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptOutside)
			continue
		}
		if len(n.Network.Containers) > 0 || networkUser(remaining, n.Network.ID, name) != "" {
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptAttached)
			continue
		}
		_, err = o.API.NetworkRemove(dctx, n.Network.ID, client.NetworkRemoveOptions{})
		switch {
		case err == nil:
			o.R.ForgetNetwork(n.Network.ID)
			add("network", name, agentv1.RemovedState_REMOVED_STATE_REMOVED, "")
			op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "removed network %s", name)
		case cerrdefs.IsNotFound(err):
			add("network", name, agentv1.RemovedState_REMOVED_STATE_ALREADY_GONE, "")
		case cerrdefs.IsConflict(err), cerrdefs.IsPermissionDenied(err):
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptAttached)
		default:
			add("network", name, agentv1.RemovedState_REMOVED_STATE_KEPT, keptFailed)
		}
	}

	// 4. The hold ends once every container of it is gone.
	if prune {
		gone := true
		for _, m := range members {
			if !removed[m.ID] {
				gone = false
			}
		}
		if gone {
			res.HoldReleased = o.R.PruneHold(params.GetHoldOperationId())
		}
	}
	if len(refused) > 0 {
		code := agentv1.MigrationFailure_MIGRATION_FAILURE_DOCKER
		if dctx.Err() != nil {
			code = agentv1.MigrationFailure_MIGRATION_FAILURE_TIMED_OUT
		}
		return out, fail(code, keptFailed+": "+strings.Join(refused, ", "))
	}
	return out, nil
}

func inProject(c container.InspectResponse, project string) bool {
	return project != "" && c.Config != nil && c.Config.Labels[inventory.LabelProject] == project
}

// networkUser names a container, running or not, that joins the network ("" when none).
func networkUser(cs []container.InspectResponse, id, name string) string {
	for _, c := range cs {
		if c.HostConfig != nil {
			if m := string(c.HostConfig.NetworkMode); m == name || m == id {
				return ctrName(c)
			}
		}
		if c.NetworkSettings == nil {
			continue
		}
		for n, ep := range c.NetworkSettings.Networks {
			if n == name || ep != nil && ep.NetworkID == id {
				return ctrName(c)
			}
		}
	}
	return ""
}

// volumeUser names a container that mounts volume v ("" when none).
func volumeUser(cs []container.InspectResponse, v string) string {
	for _, c := range cs {
		for _, m := range c.Mounts {
			if m.Type == mount.TypeVolume && m.Name == v {
				return ctrName(c)
			}
		}
	}
	return ""
}
