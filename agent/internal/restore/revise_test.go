package restore

import (
	"testing"

	"ferryway/agent/internal/backup"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// At start an extension can correct a result the central does not have yet; one it has stays.
func TestRecoveryRevisesAResultNotReported(t *testing.T) {
	for _, reported := range []bool{false, true} {
		j, err := backup.OpenJournal(t.TempDir(), nil)
		if err != nil {
			t.Fatal(err)
		}
		e := &Executor{Journal: j}
		e.Register("x.test", Extension{Revise: func(res *agentv1.OperationResult) bool {
			res.Outcome, res.Detail = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, "revised"
			return true
		}})
		e.journalStart("x1", "x.test", "")
		e.journalFinish("x.test", &agentv1.OperationResult{OperationId: "x1",
			Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED})
		if reported {
			e.AckResult("x1")
		}
		e.recoverJournal()
		en, err := j.Load("x1")
		if err != nil {
			t.Fatal(err)
		}
		res, err := en.LoadResult()
		if err != nil || (res.GetDetail() == "revised") == reported {
			t.Fatalf("reported %t: %v, %v", reported, res, err)
		}
	}
}
