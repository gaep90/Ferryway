package restore

import (
	"context"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

var restartPolicies = map[string]bool{"no": true, "always": true, "unless-stopped": true, "on-failure": true}

func validateRestartPolicy(op *agentv1.Operation) error {
	p := op.GetRestoreRestartPolicy()
	if p == nil {
		return invalid("restore.restart_policy parameters missing")
	}
	if !stackKeyPattern.MatchString(p.GetStackKey()) {
		return invalid("invalid stack key")
	}
	switch p.GetAction() {
	case agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO:
		if len(p.GetPolicies()) > 0 {
			return invalid("policies are given only to restore them")
		}
	case agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE:
		if len(p.GetPolicies()) == 0 || len(p.GetPolicies()) > maxItems {
			return invalid("policies missing")
		}
		seen := map[string]bool{}
		for _, c := range p.GetPolicies() {
			if !containerNamePattern.MatchString(c.GetContainer()) || seen[c.GetContainer()] || !restartPolicies[c.GetName()] {
				return invalid("invalid policy")
			}
			if c.GetName() != "on-failure" && c.GetMaxRetries() != 0 {
				return invalid("max retries only with on-failure")
			}
			seen[c.GetContainer()] = true
		}
	default:
		return invalid("invalid action")
	}
	return nil
}

// runRestartPolicy sets "no" on every container of the stack (so a daemon or node
// restart does not start them again: specification, migration phase C step 1, and the
// owner decision of 10 Dec on restoring elsewhere), returning the previous policies, or
// puts back the policies given. A stack with no container left (Portainer's stop removes
// them, spikes/stage0 C5) is not an error.
//
// SET_NO journals the previous policies in the state directory before changing any, so a
// repeated SET_NO (a result lost, an agent restart) returns them again instead of "no";
// a successful RESTORE drops the record.
func runRestartPolicy(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetRestoreRestartPolicy()
	setNo := p.GetAction() == agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO
	res := &agentv1.RestoreRestartPolicyResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreRestartPolicy{RestoreRestartPolicy: res}}
	r.progress("restart_policy", -1)
	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return out, err
	}
	store := e.policyStore()
	var rec *policyRecord
	if setNo {
		if rec, err = store.load(p.GetStackKey(), e.now()); err != nil {
			e.log().Warn("restart policy journal unreadable", "operation_id", r.id)
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_STATE, "restart_policy_journal")
		}
	}
	byName := map[string]string{} // container name -> ID
	journal := &policyRecord{Stack: p.GetStackKey(), At: e.now(), Containers: map[string]recordedPolicy{}}
	if st := scan.Stack(p.GetStackKey()); st != nil {
		for _, c := range st.Containers {
			byName[c.Name] = c.Inspect.ID
			if !setNo {
				continue
			}
			prev := &agentv1.RestoreContainerPolicy{Container: c.Name, Name: "no"}
			if c.Inspect.HostConfig != nil {
				if n := string(c.Inspect.HostConfig.RestartPolicy.Name); n != "" {
					prev.Name = n
				}
				prev.MaxRetries = uint32(max(c.Inspect.HostConfig.RestartPolicy.MaximumRetryCount, 0))
			}
			// Already "no" and journaled by an earlier SET_NO: that one is the previous.
			if j, ok := rec.get(c.Inspect.ID); ok && prev.Name == "no" {
				prev.Name, prev.MaxRetries = j.Policy, j.MaxRetries
			}
			journal.Containers[c.Inspect.ID] = recordedPolicy{Name: c.Name, Policy: prev.Name, MaxRetries: prev.MaxRetries}
			res.Previous = append(res.Previous, prev)
		}
	}
	if setNo && len(journal.Containers) > 0 {
		if err := store.save(journal); err != nil {
			e.log().Warn("restart policy journal not written", "operation_id", r.id)
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_STATE, "restart_policy_journal")
		}
	}
	targets := res.Previous
	if !setNo {
		targets = p.GetPolicies()
	}
	for _, t := range targets {
		id, ok := byName[t.GetContainer()]
		if !ok {
			res.Missing = append(res.Missing, t.GetContainer())
			continue
		}
		want := container.RestartPolicy{Name: container.RestartPolicyMode(t.GetName()), MaximumRetryCount: int(t.GetMaxRetries())}
		if setNo {
			want = container.RestartPolicy{Name: container.RestartPolicyDisabled}
		}
		if _, err := e.API.ContainerUpdate(ctx, id, client.ContainerUpdateOptions{RestartPolicy: &want}); err != nil {
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER, "container_update: "+t.GetContainer())
		}
		res.Applied = append(res.Applied, &agentv1.RestoreContainerPolicy{
			Container: t.GetContainer(), Name: string(want.Name), MaxRetries: uint32(max(want.MaximumRetryCount, 0)),
		})
	}
	if !setNo {
		if err := store.drop(p.GetStackKey()); err != nil {
			e.log().Warn("restart policy journal not removed", "operation_id", r.id)
		}
	}
	// Running state at the end, read again.
	for name, id := range byName {
		c, err := e.API.ContainerInspect(ctx, id, client.ContainerInspectOptions{})
		if err == nil && c.Container.State != nil && c.Container.State.Running {
			res.Running = append(res.Running, name)
		}
	}
	sortStrings(res.Running)
	return out, nil
}

// get returns the journaled policy of a container (nil record: none).
func (rec *policyRecord) get(id string) (recordedPolicy, bool) {
	if rec == nil {
		return recordedPolicy{}, false
	}
	j, ok := rec.Containers[id]
	return j, ok
}
