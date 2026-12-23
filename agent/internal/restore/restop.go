package restore

import (
	"context"
	"errors"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// stopHeldAgain is a RELOCATE stop of a stack already under the RELOCATE hold (en, h): the
// stack lives on another node, and what runs here was started since (docker start) or created
// again (a redeploy in Portainer or Compose). It stops what runs under the same hold: the
// policies saved by the first stop stay, containers the hold does not know join it, and the
// result names that hold. It differs from a first stop in two ways: nothing is ever started
// again, whatever fails (the stack would run on two nodes), and a container that cannot be
// stopped does not keep the others running. The hold stays "held" all along, so an agent
// restart in the middle starts nothing either; the operation has its own journal entry (written
// by the caller), which that restart ends as failed (recoverJournal). stopRemnant uses it for a
// first stop too, whose hold is its own.
func (e *Executor) stopHeldAgain(ctx context.Context, r *run, p *agentv1.StackStopParams, st *inventory.Stack,
	en *backup.Entry, h *holdRecord) (*agentv1.OperationResult, error) {
	res := &agentv1.StackStopResult{Held: true, HoldOperationId: en.OperationID}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackStop{StackStop: res}}

	running := map[string]bool{}
	for _, c := range st.Containers {
		running[c.Inspect.ID] = c.Inspect.State != nil && c.Inspect.State.Running
	}
	setNo := p.GetSetRestartPolicyNo()
	h.Containers = e.mergeHeld(st, h.Containers)
	h.Volumes = stackVolumes(st, h.Volumes)
	for i := range h.Containers {
		c := &h.Containers[i]
		if _, here := running[c.ID]; here {
			c.PolicySet = c.PolicySet || setNo
			c.StoppedByAgent = c.StoppedByAgent || running[c.ID]
		}
	}
	h.Running = nil
	res.PreviousPolicies = h.policies()
	// The journal first: the hold knows every container before one of them changes.
	if err := e.saveHold(en, h); err != nil {
		e.log().Warn("hold not written: nothing stopped", "operation_id", r.id, "error", err.Error())
		if en.OperationID == r.id {
			res.Held, res.HoldOperationId = false, "" // the first hold: there is none
		}
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_JOURNAL, "")
	}
	if en.OperationID == r.id {
		r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "hold of %s written (%s, kept stopped)", st.Key, h.Purpose)
	} else {
		r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "%s is already held by %s: stopping what runs again", st.Key, en.OperationID)
	}

	var badPolicy, badStop []string
	if setNo {
		r.progress("restart_policy", -1)
		for _, c := range h.Containers {
			if _, here := running[c.ID]; !here {
				continue
			}
			want := container.RestartPolicy{Name: container.RestartPolicyDisabled}
			if _, err := e.API.ContainerUpdate(ctx, c.ID, client.ContainerUpdateOptions{RestartPolicy: &want}); err != nil && !cerrdefs.IsNotFound(err) {
				r.logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "restart policy of %s not changed (%s)", c.Name, errClass(err))
				badPolicy = append(badPolicy, c.Name)
			}
		}
	}

	r.progress("stop", -1)
	stopCtx, cancel := context.WithTimeout(ctx, bounded(p.GetTimeoutS(), defaultStackStop, maxStackStop))
	defer cancel()
	var order []holdContainer
	for _, c := range h.Containers {
		if running[c.ID] {
			order = append(order, c)
		} else if _, here := running[c.ID]; here {
			res.AlreadyStopped = append(res.AlreadyStopped, c.Name)
		}
	}
	slices.SortStableFunc(order, func(a, b holdContainer) int { return b.Order - a.Order }) // reverse start order
	for _, c := range order {
		if stopCtx.Err() != nil {
			badStop = append(badStop, c.Name)
			continue
		}
		if res.StoppedAtUnixMs == 0 {
			res.StoppedAtUnixMs = e.now().UnixMilli()
		}
		r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "stopping %s", c.Name)
		if _, err := e.API.ContainerStop(stopCtx, c.ID, client.ContainerStopOptions{}); err != nil && !cerrdefs.IsNotFound(err) {
			r.logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "could not stop %s (%s)", c.Name, errClass(err))
			badStop = append(badStop, c.Name)
			continue
		}
		res.Stopped = append(res.Stopped, c.Name)
	}
	stateCtx, done := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer done()
	res.Containers = e.containerStates(stateCtx, h.Containers)
	r.logf(agentv1.LogLevel_LOG_LEVEL_INFO, "stack held by %s: %d stopped, %d already stopped, %d not stopped",
		en.OperationID, len(res.Stopped), len(res.AlreadyStopped), len(badStop))
	switch {
	case errors.Is(ctx.Err(), context.Canceled) && len(badStop)+len(badPolicy) > 0:
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_CANCELLED, "")
	case len(badStop) > 0:
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_STOP, strings.Join(badStop, ", "))
	case len(badPolicy) > 0:
		return out, sfail(agentv1.StackFailure_STACK_FAILURE_POLICY, "container_update: "+strings.Join(badPolicy, ", "))
	}
	return out, nil
}

// stopRemnant is a stop with keep_stopped of a stack no hold of this node knows: it moved to
// another node while this one could not be reached, or its hold was pruned. It takes a hold of its
// own and stops the stack as stopHeldAgain does: whatever fails, nothing is started again. The
// hold is "stopping" until the end, so that an agent restart in the middle can tell a stop that
// did not finish (recoverHolds: failed, still held).
func (e *Executor) stopRemnant(ctx context.Context, r *run, p *agentv1.StackStopParams, st *inventory.Stack) (*agentv1.OperationResult, error) {
	en := &backup.Entry{OperationID: r.id, Kind: TypeStackStop, StackKey: st.Key, CreatedAt: e.now()}
	h := &holdRecord{Purpose: purposeRelocate, State: holdStopping, KeepStopped: true, Containers: e.holdContainers(st)}
	out, err := e.stopHeldAgain(ctx, r, p, st, en, h)
	res := out.GetStackStop()
	if !res.GetHeld() {
		return out, err
	}
	h.State, h.HeldAt = holdHeld, e.now()
	if ms := res.GetStoppedAtUnixMs(); ms != 0 {
		h.StoppedAt = time.UnixMilli(ms)
	}
	if serr := e.saveHold(en, h); serr != nil {
		// On disk it stays "stopping" with keep_stopped, which counts as held.
		e.log().Warn("hold not written", "operation_id", r.id, "error", serr.Error())
	}
	return out, err
}

// mergeHeld is the container list of a hold after a new look at the stack: what is on the node
// now, with what the hold recorded about it. A container is known by its id, or by its name
// when the one the hold knew is gone (it was recreated). One is started by the hold's release
// when it ran before the first stop or runs now. A recorded container that is gone stays only
// when the release would have started it, to be reported missing.
func (e *Executor) mergeHeld(st *inventory.Stack, held []holdContainer) []holdContainer {
	here := map[string]bool{}
	for _, c := range st.Containers {
		here[c.Inspect.ID] = true
	}
	byID, goneByName := map[string]holdContainer{}, map[string]holdContainer{}
	for _, c := range held {
		if here[c.ID] {
			byID[c.ID] = c
		} else {
			goneByName[c.Name] = c
		}
	}
	known := map[string]holdContainer{} // by the id on the node now
	for _, c := range st.Containers {
		k, ok := byID[c.Inspect.ID]
		if !ok {
			if k, ok = goneByName[c.Name]; ok {
				delete(goneByName, c.Name)
			}
		}
		if ok {
			known[c.Inspect.ID] = k
		}
	}
	out := e.holdContainersWith(st, func(id string) bool { return known[id].WasRunning })
	for i := range out {
		c := &out[i]
		k, ok := known[c.ID]
		if !ok {
			continue
		}
		c.StoppedByAgent, c.PolicySet = k.StoppedByAgent, k.PolicySet
		if k.PolicySet {
			c.Policy, c.MaxRetries = k.Policy, k.MaxRetries
		}
	}
	for _, c := range held {
		if _, gone := goneByName[c.Name]; gone && !here[c.ID] && c.StoppedByAgent {
			out = append(out, c)
		}
	}
	return out
}
