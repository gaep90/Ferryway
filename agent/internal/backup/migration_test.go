package backup

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

const testMigrationID = "0193b8a0-0000-7000-8000-0000000000aa"

func migOp(id string, mode agentv1.MigrationCopyMode, hold string, p *agentv1.BackupParams) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeMigrationCopy, DeadlineUnixMs: time.Now().Add(5 * time.Minute).UnixMilli(),
		TypedParams: &agentv1.Operation_MigrationCopy{MigrationCopy: &agentv1.MigrationCopyParams{
			Backup: p, Mode: mode, HoldOperationId: hold, MigrationId: testMigrationID}}}
}

const (
	hot   = agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_HOT
	final = agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_FINAL
)

// copyArgs returns the arguments of the copy's service container (not the probe).
func (e *fakeEngine) copyArgs() []string {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, s := range e.services {
		if !isProbe(s) {
			return slices.Clone(s.spec.Cmd)
		}
	}
	return nil
}

func stopsOrStarts(calls []string) []string { return filter(calls, "stop:", "start:") }

func steps(r *agentv1.OperationResult) []string {
	var out []string
	for _, s := range r.GetMigrationCopy().GetCopy().GetSteps() {
		out = append(out, s.GetStep()+":"+s.GetState())
	}
	return out
}

func TestMigrationCopyHot(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	h.ex.Held = func(string) bool { return false }
	h.ex.Handle(migOp("op-hot", hot, "", params()), h.send)
	r := h.result("op-hot")
	mc := r.GetMigrationCopy()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || mc.GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NONE ||
		mc.GetCopy().GetSnapshotId() != snapID || mc.GetCopy().GetStackTouched() || r.GetBackup() != nil {
		t.Fatalf("got %v", r)
	}
	if got := stopsOrStarts(e.Calls()); len(got) != 0 {
		t.Fatalf("a migration copy touched the stack: %v", got)
	}
	h.allRunning()
	if s := steps(r); !slices.Equal(s, []string{"prepare:running", "prepare:done", "copy:running", "copy:done"}) {
		t.Fatalf("steps %v", s)
	}
	args := strings.Join(e.copyArgs(), " ")
	if !strings.Contains(args, "fw-kind=data,fw-node="+testNodeID+",fw-copy=precopy,fw-migration="+testMigrationID) ||
		!strings.Contains(args, "--force") {
		t.Fatalf("copy args %s", args)
	}
	// The result is resent as restore_result (P26), the entry is the backup executor's.
	var je *agentv1.JournalEntry
	for _, x := range h.ex.ResyncEntries() {
		if x.GetOperationId() == "op-hot" {
			je = x
		}
	}
	if je.GetType() != TypeMigrationCopy || je.GetRestoreResult().GetMigrationCopy().GetCopy().GetSnapshotId() != snapID {
		t.Fatalf("resync %v", je)
	}
	h.noSecret()
}

func TestMigrationCopyHotOnHeldStack(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	h.ex.Held = func(string) bool { return true }
	h.ex.Handle(migOp("op-held", hot, "", params()), h.send)
	r := h.result("op-held")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
		r.GetMigrationCopy().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_STACK_HELD || r.GetDetail() != "stack_held" {
		t.Fatalf("got %v", r)
	}
	if len(e.copyArgs()) != 0 || len(filter(e.Calls(), "run:")) != 0 {
		t.Fatalf("restic ran: %v", e.Calls())
	}
}

func stopAll(e *fakeEngine) {
	for _, id := range []string{"id-db", "id-app", "id-side"} {
		e.ctrs[id].running = false
	}
}

func TestMigrationCopyFinal(t *testing.T) {
	e := newFakeStack()
	stopAll(e)
	e.script = okScript
	h := newHarness(t, e)
	var asked []string
	h.ex.RelocateHold = func(key, hold string) bool { asked = append(asked, key+"/"+hold); return hold == "op-stop" }
	p := params(func(p *agentv1.BackupParams) { p.DowntimeLimitS = 600 })
	h.ex.Handle(migOp("op-final", final, "op-stop", p), h.send)
	r := h.result("op-final")
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED ||
		r.GetMigrationCopy().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_NONE {
		t.Fatalf("got %v", r)
	}
	if got := stopsOrStarts(e.Calls()); len(got) != 0 {
		t.Fatalf("a final copy touched the stack: %v", got)
	}
	// Checked before restic (twice: admission state, after the preflight) and after it.
	if len(asked) != 3 || asked[0] != "compose:wa6-demo/op-stop" {
		t.Fatalf("hold checks %v", asked)
	}
	if args := strings.Join(e.copyArgs(), " "); strings.Contains(args, "fw-copy") || strings.Contains(args, "fw-migration") {
		t.Fatalf("final copy has precopy tags: %s", args)
	}
	for _, n := range []string{"wa6-demo-db-1", "wa6-demo-app-1"} {
		if e.running(n) {
			t.Fatalf("%s started", n)
		}
	}
}

// Without --parent restic picks the newest snapshot of the host by itself, which can be a hot one
// whose content is not the stopped stack's: a copy names the parent the central gave, or reads
// every file.
func TestMigrationCopyAlwaysNamesItsReference(t *testing.T) {
	for _, c := range []struct {
		name   string
		mode   agentv1.MigrationCopyMode
		hold   string
		mut    func(*agentv1.BackupParams)
		parent string
		reason string
	}{
		{"final with the last copy", final, "op-stop", func(*agentv1.BackupParams) {}, parentID, ""},
		{"final without a copy", final, "op-stop", func(p *agentv1.BackupParams) { p.ParentSnapshotId = "" }, "", fullFirstCopy},
		{"final, read everything", final, "op-stop", func(p *agentv1.BackupParams) { p.FullCheck = true }, "", fullOption},
		{"hot without a copy", hot, "", func(p *agentv1.BackupParams) { p.ParentSnapshotId = "" }, "", fullFirstCopy},
	} {
		t.Run(c.name, func(t *testing.T) {
			e := newFakeStack()
			if c.hold != "" {
				stopAll(e)
			}
			e.script = okScript
			h := newHarness(t, e)
			h.ex.RelocateHold = func(string, string) bool { return true }
			h.ex.Handle(migOp("op-ref", c.mode, c.hold, params(c.mut)), h.send)
			r := h.result("op-ref")
			if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
				t.Fatalf("got %v", r)
			}
			args := e.copyArgs()
			parent := ""
			if i := slices.Index(args, "--parent"); i >= 0 {
				parent = args[i+1]
			}
			if parent != c.parent || slices.Contains(args, "--force") != (c.parent == "") {
				t.Fatalf("copy args %v", args)
			}
			if got := r.GetMigrationCopy().GetCopy().GetFullCheckReason(); got != c.reason {
				t.Fatalf("reason %q, want %q", got, c.reason)
			}
		})
	}
}

// The hot copy of a migration is the first pass of its final copy: it reads every file and says
// whether one changed since the parent without a sign restic would see. The final copy is another
// operation, so the central reads the answer and asks for the full reading.
func TestMigrationHotCopyLooksForHiddenChanges(t *testing.T) {
	const f = `/data/volumes/wa6-demo-data/x`
	node := func(ctime string) string {
		return `{"message_type":"node","type":"file","path":"` + f + `","size":10,"mtime":"2026-12-01T10:00:00Z","ctime":"` + ctime + `","inode":7}`
	}
	changed := []string{`{"message_type":"change","path":"` + f + `","modifier":"M"}`, `{"message_type":"statistics"}`}
	same := map[string][]string{parentID: {node("2026-12-01T10:00:00Z")}, snapID: {node("2026-12-01T10:00:00Z")}}
	moved := map[string][]string{parentID: {node("2026-12-01T10:00:00Z")}, snapID: {node("2026-12-02T10:00:00Z")}}
	for name, c := range map[string]struct {
		rs     restic
		reason string
	}{
		"touched files only":     {restic{diff: changed, ls: moved}, ""},
		"changed without a sign": {restic{diff: changed, ls: same}, fullHiddenChange},
		"comparison failed":      {restic{diffExit: 1}, fullCheckFailed},
	} {
		t.Run(name, func(t *testing.T) {
			e := newFakeStack()
			e.script = c.rs.script
			h := newHarness(t, e)
			h.ex.Handle(migOp("op-hot", hot, "", params()), h.send)
			r := h.result("op-hot")
			copy := r.GetMigrationCopy().GetCopy()
			if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || copy.GetSnapshotId() != snapID {
				t.Fatalf("got %v", r)
			}
			if args := h.service(isCold).spec.Cmd; !slices.Contains(args, "--force") || slices.Contains(args, "--parent") {
				t.Errorf("the hot copy must read every file: %v", args)
			}
			if got := copy.GetFullCheckReason(); got != c.reason {
				t.Errorf("reason %q, want %q", got, c.reason)
			}
			h.untouched()
		})
	}
}

func TestMigrationCopyFinalGates(t *testing.T) {
	t.Run("hold missing", func(t *testing.T) {
		e := newFakeStack()
		stopAll(e)
		e.script = okScript
		h := newHarness(t, e)
		h.ex.RelocateHold = func(string, string) bool { return false }
		h.ex.Handle(migOp("op-f1", final, "op-stop", params()), h.send)
		r := h.result("op-f1")
		if r.GetMigrationCopy().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_HOLD_MISSING ||
			r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || len(e.copyArgs()) != 0 {
			t.Fatalf("got %v", r)
		}
	})
	t.Run("running", func(t *testing.T) {
		e := newFakeStack()
		e.script = okScript
		h := newHarness(t, e)
		h.ex.RelocateHold = func(string, string) bool { return true }
		h.ex.Handle(migOp("op-f2", final, "op-stop", params()), h.send)
		r := h.result("op-f2")
		if r.GetMigrationCopy().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_RUNNING ||
			!strings.HasPrefix(r.GetDetail(), "running: ") || len(e.copyArgs()) != 0 {
			t.Fatalf("got %v", r)
		}
		if got := stopsOrStarts(e.Calls()); len(got) != 0 {
			t.Fatalf("touched: %v", got)
		}
	})
	t.Run("started during copy", func(t *testing.T) {
		e := newFakeStack()
		stopAll(e)
		e.script = func(e *fakeEngine, s *fakeService) {
			if !isProbe(s) {
				e.mu.Lock()
				e.ctrs["id-db"].running = true // started by hand while restic runs
				e.mu.Unlock()
			}
			okScript(e, s)
		}
		h := newHarness(t, e)
		h.ex.RelocateHold = func(string, string) bool { return true }
		h.ex.Handle(migOp("op-f3", final, "op-stop", params()), h.send)
		r := h.result("op-f3")
		mc := r.GetMigrationCopy()
		if mc.GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_STARTED_DURING_COPY ||
			r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || mc.GetCopy().GetSnapshotId() != snapID ||
			r.GetDetail() != "started_during_copy: wa6-demo-db-1" {
			t.Fatalf("got %v", r)
		}
	})
}

// A redeploy during the final copy (Portainer, a GitOps update, compose up --force-recreate)
// replaces the containers: the gate looks at the stack, not at the ids it knew. A container that
// ran for a while and stopped wrote during the copy too.
func TestMigrationCopyFinalStackChangedDuringCopy(t *testing.T) {
	recreated := func(e *fakeEngine, id string, running bool) {
		c := *e.ctrs[id]
		delete(e.ctrs, id)
		c.id, c.running, c.startedAt = id+"-new", running, c.startedAt.Add(time.Hour)
		e.ctrs[c.id] = &c
	}
	scanFails := false
	for name, c := range map[string]struct {
		during func(e *fakeEngine)
		detail string
	}{
		"recreated, running": {func(e *fakeEngine) { recreated(e, "id-db", true); recreated(e, "id-app", true) }, "started_during_copy: wa6-demo-app-1"},
		"recreated, stopped": {func(e *fakeEngine) { recreated(e, "id-db", false) }, "started_during_copy: wa6-demo-db-1"},
		"added": {func(e *fakeEngine) {
			e.ctrs["id-x"] = &fakeCtr{id: "id-x", name: "wa6-demo-job-run-1", service: "job", running: true}
		}, "started_during_copy: wa6-demo-job-run-1"},
		"removed":             {func(e *fakeEngine) { delete(e.ctrs, "id-side") }, "started_during_copy: wa6-demo-side-1"},
		"started and stopped": {func(e *fakeEngine) { e.ctrs["id-db"].startedAt = e.ctrs["id-db"].startedAt.Add(time.Hour) }, "started_during_copy: wa6-demo-db-1"},
		"scan fails":          {func(*fakeEngine) { scanFails = true }, "started_during_copy: docker_unreachable"},
	} {
		t.Run(name, func(t *testing.T) {
			scanFails = false
			e := newFakeStack()
			stopAll(e)
			e.script = func(e *fakeEngine, s *fakeService) {
				if !isProbe(s) {
					e.mu.Lock()
					c.during(e)
					e.mu.Unlock()
				}
				okScript(e, s)
			}
			h := newHarness(t, e)
			h.ex.Scan = func(ctx context.Context) (*inventory.Scan, error) {
				e.mu.Lock()
				failed := scanFails
				e.mu.Unlock()
				if failed {
					return nil, errors.New("test: engine down")
				}
				return e.Scan(ctx)
			}
			h.ex.RelocateHold = func(string, string) bool { return true }
			h.ex.Handle(migOp("op-f4", final, "op-stop", params()), h.send)
			r := h.result("op-f4")
			if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
				r.GetMigrationCopy().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_STARTED_DURING_COPY || r.GetDetail() != c.detail {
				t.Fatalf("got %v", r)
			}
			if got := stopsOrStarts(e.Calls()); len(got) != 0 {
				t.Fatalf("touched: %v", got)
			}
		})
	}
}

func TestMigrationCopyDowntimeLimit(t *testing.T) {
	e := newFakeStack()
	stopAll(e)
	e.script = blockingScript(false)
	h := newHarness(t, e)
	h.ex.RelocateHold = func(string, string) bool { return true }
	h.ex.Handle(migOp("op-dl", final, "op-stop", params(func(p *agentv1.BackupParams) { p.DowntimeLimitS = 1 })), h.send)
	r := h.result("op-dl")
	mc := r.GetMigrationCopy()
	if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT ||
		mc.GetCopy().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_LIMIT ||
		mc.GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_COPY {
		t.Fatalf("got %v", r)
	}
	if got := stopsOrStarts(e.Calls()); len(got) != 0 {
		t.Fatalf("touched: %v", got)
	}
}

func TestMigrationCopyValidation(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	h := newHarness(t, e)
	cases := map[string]*agentv1.Operation{
		"op-v1": migOp("op-v1", final, "", params()),
		"op-v2": migOp("op-v2", hot, "op-stop", params()),
		"op-v3": migOp("op-v3", agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_UNSPECIFIED, "", params()),
		"op-v4": {OperationId: "op-v4", Type: TypeMigrationCopy, DeadlineUnixMs: time.Now().Add(time.Minute).UnixMilli()},
	}
	bad := migOp("op-v5", hot, "", params())
	bad.GetMigrationCopy().MigrationId = "../x"
	cases["op-v5"] = bad
	for id, o := range cases {
		h.ex.Handle(o, h.send)
		if r := h.rejected(id); r.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
			t.Errorf("%s: %v", id, r)
		}
	}
}

func TestMigrationCopyRecoveryNeverStarts(t *testing.T) {
	e := newFakeStack()
	stopAll(e)
	e.script = blockingScript(false)
	dir := t.TempDir()
	ex := newExecutor(e, dir)
	en := &Entry{OperationID: "op-mc", Kind: TypeMigrationCopy, StackKey: "compose:wa6-demo", State: StateCopying,
		HealthTimeoutS: 2, Mode: modeFinal, HoldID: "op-stop", Containers: []JContainer{
			{ID: "id-db", Name: "wa6-demo-db-1", Order: -1}, {ID: "id-app", Name: "wa6-demo-app-1", Order: -1}}}
	if err := ex.Journal.Create(en); err != nil {
		t.Fatal(err)
	}
	if err := ex.Recover(context.Background()); err != nil {
		t.Fatal(err)
	}
	if got := stopsOrStarts(e.Calls()); len(got) != 0 {
		t.Fatalf("recovery touched the stack: %v", got)
	}
	var je *agentv1.JournalEntry
	for _, x := range ex.ResyncEntries() {
		if x.GetOperationId() == "op-mc" {
			je = x
		}
	}
	mc := je.GetRestoreResult().GetMigrationCopy()
	if je.GetState() != "finished" || mc.GetCopy().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_INTERRUPTED {
		t.Fatalf("resync %v", je)
	}
}
