package backup

import (
	"context"
	"regexp"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// migration.copy (docs/dev/phase2-design.md, "Agent contract"): the stage 6 copy without the
// stop, the start and the health wait. Same admission, journal entry (kind migration.copy),
// service container, preflight, snapshot layout, unreadable files, cancel and resent result
// as a backup; the result is a MigrationCopyResult wrapping the BackupResult.
//
//   - HOT (phase B): the stack runs; refused when it is held stopped (STACK_HELD). Data tags
//     are the stage 6 tags plus fw-copy=precopy and fw-migration=<id>.
//   - FINAL (phase C): the stack is held by hold_operation_id (an active RELOCATE hold) and no
//     container of it runs. Both are checked before restic and again after it, each time on a new
//     scan of the stack: a container found running afterwards, started and stopped meanwhile,
//     recreated, added or removed fails STARTED_DURING_COPY (the snapshot is reported, not to be
//     used). downtime_limit_s is the time left of the stack's limit; past it the copy is
//     interrupted (BACKUP_FAILURE_DOWNTIME_LIMIT) and the stack stays stopped.
//
// The two are the two passes of a backup (hot.go), in two operations. HOT reads every file
// (--force) and compares what it read with the parent the central gives: the result's
// full_check_reason says what the final copy must do. FINAL names that parent (never a hot
// snapshot), or reads every file when the central gives none or asks for it (full_check): without
// either restic would pick the newest snapshot of the node by itself.
//
// Neither mode ever stops or starts a container, also after an agent restart (Recover).

// TypeMigrationCopy is the phase 2 copy type.
const TypeMigrationCopy = "migration.copy"

const (
	modeHot   = "hot"
	modeFinal = "final"
	// hotCopyLimit bounds a HOT copy (the stack keeps running).
	hotCopyLimit = 24 * time.Hour
)

var migrationIDPattern = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9-]{0,63}$`)

type migrationRun struct {
	mode        agentv1.MigrationCopyMode
	holdID      string
	migrationID string
	// failure is the copy's own failure (hold, running containers); NONE otherwise.
	failure agentv1.MigrationFailure
}

func validateMigrationCopy(p *agentv1.MigrationCopyParams) (*migrationRun, error) {
	if p == nil {
		return nil, invalid("migration.copy parameters missing")
	}
	m := &migrationRun{mode: p.GetMode(), holdID: p.GetHoldOperationId(), migrationID: p.GetMigrationId()}
	if !migrationIDPattern.MatchString(m.migrationID) {
		return nil, invalid("invalid migration id")
	}
	switch m.mode {
	case agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_HOT:
		if m.holdID != "" {
			return nil, invalid("a hot copy takes no hold")
		}
	case agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_FINAL:
		if !ValidID(m.holdID) {
			return nil, invalid("a final copy needs the hold operation id")
		}
	default:
		return nil, invalid("invalid copy mode")
	}
	return m, nil
}

func (m *migrationRun) modeName() string {
	if m.mode == agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_FINAL {
		return modeFinal
	}
	return modeHot
}

func (m *migrationRun) final() bool {
	return m.mode == agentv1.MigrationCopyMode_MIGRATION_COPY_MODE_FINAL
}

// extraTags are the tags added to the stage 6 data tags (HOT only: a FINAL copy is an
// ordinary cold copy of the stack).
func (m *migrationRun) extraTags() []string {
	if m.final() {
		return nil
	}
	return []string{"fw-copy=precopy", "fw-migration=" + m.migrationID}
}

// result wraps the backup result; the outcome follows the backup's, a copy failure of its
// own (hold, running container) fails the operation.
func (m *migrationRun) result(outcome agentv1.OperationOutcome, br *agentv1.BackupResult) (agentv1.OperationOutcome, *agentv1.OperationResult_MigrationCopy) {
	br.StackTouched = false
	f := m.failure
	switch {
	case f != 0 && f != agentv1.MigrationFailure_MIGRATION_FAILURE_NONE:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
	case br.GetFailure() == agentv1.BackupFailure_BACKUP_FAILURE_NONE:
		f = agentv1.MigrationFailure_MIGRATION_FAILURE_NONE
	case br.GetFailure() == agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED:
		f = agentv1.MigrationFailure_MIGRATION_FAILURE_CANCELLED
	case br.GetFailure() == agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL:
		f = agentv1.MigrationFailure_MIGRATION_FAILURE_JOURNAL
	default:
		f = agentv1.MigrationFailure_MIGRATION_FAILURE_COPY
	}
	return outcome, &agentv1.OperationResult_MigrationCopy{MigrationCopy: &agentv1.MigrationCopyResult{Failure: f, Copy: br}}
}

// migrationGate checks the mode's condition on the stack: HOT not held; FINAL held by the
// given hold with nothing running. It returns the failure and its detail.
func (e *Executor) migrationGate(r *run, after bool) (agentv1.MigrationFailure, string) {
	m, key := r.mig, r.p.GetStackKey()
	if !m.final() {
		if e.Held != nil && e.Held(key) {
			return agentv1.MigrationFailure_MIGRATION_FAILURE_STACK_HELD, "stack_held"
		}
		return agentv1.MigrationFailure_MIGRATION_FAILURE_NONE, ""
	}
	if name := e.notCold(r, after); name != "" {
		if after {
			return agentv1.MigrationFailure_MIGRATION_FAILURE_STARTED_DURING_COPY, "started_during_copy: " + name
		}
		return agentv1.MigrationFailure_MIGRATION_FAILURE_RUNNING, "running: " + name
	}
	if e.RelocateHold == nil || !e.RelocateHold(key, m.holdID) {
		return agentv1.MigrationFailure_MIGRATION_FAILURE_HOLD_MISSING, "hold_missing"
	}
	return agentv1.MigrationFailure_MIGRATION_FAILURE_NONE, ""
}

// notCold scans the stack now, by its key (a redeploy gives its containers new ids), and names a
// container that runs ("" when none does). After the copy it also names one that is not what the
// copy began with: started since (also when it stopped again), new, or gone. A failed scan counts
// as running: a stack whose state is unknown is never copied as cold.
func (e *Executor) notCold(r *run, after bool) string {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(r.ctx), e.Timing.ScanTimeout)
	defer cancel()
	scan, err := e.Scan(ctx)
	if err != nil {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "docker not reachable: the state of the stack is unknown")
		return "docker_unreachable"
	}
	began := map[string]Member{}
	if after {
		for _, m := range r.plan.Members {
			began[m.ID] = m
		}
	}
	changed := ""
	if st := scan.Stack(r.p.GetStackKey()); st != nil {
		for _, c := range st.Containers {
			s := c.Inspect.State
			if s == nil || s.Running || s.Restarting {
				return c.Name
			}
			if !after {
				continue
			}
			m, known := began[c.Inspect.ID]
			delete(began, c.Inspect.ID)
			startedAt, _ := time.Parse(time.RFC3339Nano, s.StartedAt)
			if changed == "" && (!known || !startedAt.Equal(m.StartedAt)) {
				changed = c.Name
			}
		}
	}
	if changed == "" && len(began) > 0 {
		for _, m := range r.plan.Members {
			if _, gone := began[m.ID]; gone {
				return m.Name
			}
		}
	}
	return changed
}

// executeMigration runs a migration.copy: gate, preflight, scan again, gate, copy, gate.
func (e *Executor) executeMigration(r *run) {
	e.step(r, StepPrepare, StepRunning, "")
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "migration copy (%s) of %s: %d containers; %d volumes, %d binds",
		r.mig.modeName(), r.p.GetStackKey(), len(r.plan.Members), len(r.p.GetVolumes()), len(r.p.GetBinds()))
	early := func(f agentv1.BackupFailure, detail string) { e.finishEarly(r, f, detail, true) }
	gate := func(after bool) string {
		f, detail := e.migrationGate(r, after)
		if f == agentv1.MigrationFailure_MIGRATION_FAILURE_NONE {
			return ""
		}
		r.mig.failure = f
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "%s", detail)
		if !after {
			early(agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED, detail)
		}
		return detail
	}
	if c := cause(r); c != nil {
		f, detail := abortFailure(c)
		early(f, detail)
		return
	}
	if gate(false) != "" {
		return
	}
	if f, detail := e.preflight(r); f != agentv1.BackupFailure_BACKUP_FAILURE_NONE {
		if c := cause(r); c != nil {
			f, detail = abortFailure(c)
		}
		early(f, detail)
		return
	}
	if f, detail := e.refreshPlan(r); f != agentv1.BackupFailure_BACKUP_FAILURE_NONE {
		early(f, detail)
		return
	}
	if c := cause(r); c != nil {
		f, detail := abortFailure(c)
		early(f, detail)
		return
	}
	if gate(false) != "" {
		return
	}
	e.step(r, StepPrepare, StepDone, "")

	// FINAL: the time left of the stack's downtime limit bounds the copy (P15). HOT: 24 h
	// (contract table "Types"). Past it the copy is interrupted: DOWNTIME_LIMIT, timed out.
	if !r.mig.final() {
		r.settings.DowntimeLimit = hotCopyLimit
	}
	r.entry.FullCheck = fullCheckOf(r.p)
	r.entry.DowntimeDeadline = e.Clock.Now().Add(r.settings.DowntimeLimit)
	_ = e.save(r)
	e.wg.Add(1)
	go e.downtimeTimer(r)
	failure, detail := e.copy(r)
	r.mu.Lock()
	r.copyEnded = true
	copyOK := r.copyOK
	cancelled := r.cancelled
	r.mu.Unlock()
	if c := cause(r); c != nil && failure == 0 && !copyOK {
		failure, detail = abortFailure(c)
	}
	if cancelled {
		failure, detail = agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED, "cancelled"
	}
	if r.mig.final() {
		if d := gate(true); d != "" && failure == 0 {
			detail = d
		}
	}
	outcome := agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
	switch failure {
	case 0:
		failure = agentv1.BackupFailure_BACKUP_FAILURE_NONE
	case agentv1.BackupFailure_BACKUP_FAILURE_CANCELLED:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED
	case agentv1.BackupFailure_BACKUP_FAILURE_DOWNTIME_LIMIT:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT
	default:
		outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
	}
	br := e.resultOf(r.entry)
	br.Failure, br.Warnings = failure, r.warnings
	e.finish(r, outcome, detail, br, true)
}
