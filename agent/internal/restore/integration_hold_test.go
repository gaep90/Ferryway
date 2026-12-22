//go:build integration

package restore

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// TestIntegrationHold: stack.stop and stack.start against a real Engine (busybox only, no
// repository). Every object is named $FW_IT_PREFIX-hold-* and removed at the end.
// Checked: policy "no" read back from the Engine while held and put back by the start;
// the agent "restarting" (a new executor on the same journal) starts an in-place hold
// again and leaves a relocate hold stopped; a stack started again under a relocate hold, one
// container recreated, is stopped again by the next relocate stop.
func TestIntegrationHold(t *testing.T) {
	prefix := os.Getenv("FW_IT_PREFIX")
	if prefix == "" {
		t.Skip("FW_IT_PREFIX not set (run with ./dev go-it-restore)")
	}
	ctx := context.Background()
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	project := prefix + "-hold"
	var ids []string
	defer func() {
		for _, id := range ids {
			_, _ = dc.ContainerRemove(context.Background(), id, client.ContainerRemoveOptions{Force: true})
		}
	}()
	stopTimeout := 1
	create := func(svc string) string {
		t.Helper()
		r, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: project + "-" + svc + "-1",
			Config: &container.Config{Image: itBusy, Cmd: []string{"sleep", "3600"}, StopTimeout: &stopTimeout,
				Labels: map[string]string{inventory.LabelProject: project, inventory.LabelService: svc}},
			HostConfig: &container.HostConfig{RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyAlways}}})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := dc.ContainerStart(ctx, r.ID, client.ContainerStartOptions{}); err != nil {
			t.Fatal(err)
		}
		return r.ID
	}
	for _, svc := range []string{"db", "web"} {
		ids = append(ids, create(svc))
	}
	journal, err := backup.OpenJournal(t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	newExec := func() *Executor {
		return &Executor{API: dc, Scanner: &inventory.Scanner{API: dc, Hostname: os.Hostname}, Journal: journal,
			Stability: 2 * time.Second}
	}
	h := newHarness(t) // its frame recorder
	h.e = newExec()
	key := "compose:" + project
	policies := func() (running int, no int) {
		for _, id := range ids {
			c, err := dc.ContainerInspect(ctx, id, client.ContainerInspectOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if c.Container.State.Running {
				running++
			}
			if c.Container.HostConfig.RestartPolicy.Name == container.RestartPolicyDisabled {
				no++
			}
		}
		return running, no
	}
	op := func(id string, purpose agentv1.StackHoldPurpose) *agentv1.Operation {
		return &agentv1.Operation{OperationId: id, Type: TypeStackStop, TypedParams: &agentv1.Operation_StackStop{
			StackStop: &agentv1.StackStopParams{StackKey: key, Purpose: purpose, SetRestartPolicyNo: true}}}
	}

	res, _ := h.do(op("hold-1", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE))
	if !res.GetStackStop().GetHeld() {
		t.Fatalf("stop: %v", res)
	}
	if running, no := policies(); running != 0 || no != 2 {
		t.Fatalf("held: running %d, policy no %d", running, no)
	}
	res, _ = h.do(&agentv1.Operation{OperationId: "hold-2", Type: TypeStackStart, TypedParams: &agentv1.Operation_StackStart{
		StackStart: &agentv1.StackStartParams{StackKey: key, Mode: agentv1.StackStartMode_STACK_START_MODE_HELD,
			HoldOperationId: "hold-1", RestoreRestartPolicy: true, HealthTimeoutS: 60}}})
	if !res.GetStackStart().GetHealthy() {
		t.Fatalf("start: %v", res)
	}
	if running, no := policies(); running != 2 || no != 0 {
		t.Fatalf("started: running %d, policy no %d", running, no)
	}

	// Agent restart while held in place: started again at once.
	if res, _ := h.do(op("hold-3", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RESTORE_IN_PLACE)); !res.GetStackStop().GetHeld() {
		t.Fatalf("stop: %v", res)
	}
	newExec().recoverHolds(ctx)
	if running, no := policies(); running != 2 || no != 0 {
		t.Fatalf("after agent start (in place): running %d, policy no %d", running, no)
	}

	// Agent restart while held for a relocation: stays stopped with policy "no".
	h.e = newExec()
	if res, _ := h.do(op("hold-4", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE)); !res.GetStackStop().GetHeld() {
		t.Fatalf("stop: %v", res)
	}
	again := newExec()
	again.recoverHolds(ctx)
	if running, no := policies(); running != 0 || no != 2 || !again.Held(key) {
		t.Fatalf("after agent start (relocate): running %d, policy no %d", running, no)
	}

	// Started again by hand, with one container recreated under the same name and its own
	// policy (a redeploy): the next relocate stop stops both under the first hold.
	if _, err := dc.ContainerStart(ctx, ids[0], client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	if _, err := dc.ContainerRemove(ctx, ids[1], client.ContainerRemoveOptions{Force: true}); err != nil {
		t.Fatal(err)
	}
	ids[1] = create("web")
	if running, no := policies(); running != 2 || no != 1 {
		t.Fatalf("started by hand: running %d, policy no %d", running, no)
	}
	h.e = again
	res, _ = h.do(op("hold-5", agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE))
	if r := res.GetStackStop(); res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED ||
		!r.GetHeld() || r.GetHoldOperationId() != "hold-4" || len(r.GetStopped()) != 2 {
		t.Fatalf("stop again: %v", res)
	}
	if running, no := policies(); running != 0 || no != 2 {
		t.Fatalf("stopped again: running %d, policy no %d", running, no)
	}
	// The first hold still starts the whole stack, with the policies of before it.
	res, _ = h.do(&agentv1.Operation{OperationId: "hold-6", Type: TypeStackStart, TypedParams: &agentv1.Operation_StackStart{
		StackStart: &agentv1.StackStartParams{StackKey: key, Mode: agentv1.StackStartMode_STACK_START_MODE_HELD,
			HoldOperationId: "hold-4", RestoreRestartPolicy: true, HealthTimeoutS: 60}}})
	if !res.GetStackStart().GetHealthy() || again.Held(key) {
		t.Fatalf("start: %v", res)
	}
	if running, no := policies(); running != 2 || no != 0 {
		t.Fatalf("started: running %d, policy no %d", running, no)
	}
}
