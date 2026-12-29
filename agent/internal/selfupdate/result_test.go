package selfupdate

import (
	"testing"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// A new agent that runs journals its success before it has connected. When it never connects
// the old one comes back: the result must say so, not "succeeded".
func TestSuccessIsRevisedWhenTheOldAgentIsBack(t *testing.T) {
	r := &record{OperationID: "u1", OldID: "old", NewID: "new", ImageID: "sha256:1", Failure: failNotConnected}
	success := func() *agentv1.OperationResult {
		res := &agentv1.OperationResult{OperationId: "u1", Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED}
		outcome(r, "new", res)
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("new agent: %v", res)
		}
		return res
	}
	res := success()
	if !revise(r, "old", res) {
		t.Fatal("not revised")
	}
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
		res.GetAgentUpdate().GetFailure() != agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NOT_CONNECTED ||
		res.GetAgentUpdate().GetImageId() != "" {
		t.Fatalf("revised: %v", res)
	}
	if revise(r, "old", res) {
		t.Fatal("a failure is revised again")
	}
	for name, c := range map[string]struct {
		r   *record
		own string
	}{
		"the new agent itself": {r, "new"},
		"own id unknown":       {r, ""},
		"another update":       {&record{OperationID: "u2", OldID: "old", NewID: "new"}, "old"},
		"no record":            {nil, "old"},
	} {
		if res := success(); revise(c.r, c.own, res) || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Errorf("%s: revised to %v", name, res)
		}
	}
}
