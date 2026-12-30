package restore

import (
	"fmt"
	"slices"

	"ferryway/agent/internal/backup"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Journal of the restore and stack operations (stage 10 integrator note 2): one entry per
// accepted operation in the stage 6 journal directory, kind = the operation type. The
// entry is created before OperationAccepted is sent and holds the OperationResult once the
// operation ends (the repository password is never in a result; the values of network labels
// and options leave the entry with the acknowledgement, Extension.Acknowledged). Entries are
// reported in every Resync until the central acknowledges the result (BackupResultAck);
// an entry left running by an agent restart ends as failed ("interrupted").

const (
	journalRunning  = "running"
	journalFinished = "finished"
	// maxResyncFull bounds the full results carried by one Resync (newest first); every
	// unacknowledged result is listed, older ones by outcome only.
	maxResyncFull = 20
	// interruptedDetail is the detail of an operation the agent did not finish.
	interruptedDetail = "interrupted: the agent restarted during the operation"
)

// journalStart records an accepted operation. A failed write is logged: the result is
// still kept in memory and resent (the restore-ids record already prevents a second run).
func (e *Executor) journalStart(id, opType, stackKey string) {
	if e.Journal == nil {
		return
	}
	en := &backup.Entry{OperationID: id, Kind: opType, StackKey: stackKey, State: journalRunning}
	if err := e.Journal.Create(en); err != nil {
		e.log().Warn("journal entry not written", "operation_id", id, "error", err.Error())
	}
}

// journalFinish stores the result in the operation's entry. A stack.stop entry keeps the
// hold state (the hold outlives the operation).
func (e *Executor) journalFinish(opType string, res *agentv1.OperationResult) {
	if e.Journal == nil {
		return
	}
	id := res.GetOperationId()
	e.holdMu.Lock()
	defer e.holdMu.Unlock()
	en, err := e.Journal.Load(id)
	if err != nil {
		en = &backup.Entry{OperationID: id, Kind: opType, State: journalRunning, CreatedAt: e.now()}
	}
	if err := en.SetResult(res); err != nil {
		e.log().Warn("result not encodable: not journaled", "operation_id", id, "error", err.Error())
		return
	}
	en.Outcome, en.Detail = res.GetOutcome().String(), res.GetDetail()
	if opType != TypeStackStop || holdOf(en) == nil || holdOf(en).State == holdReleased {
		en.State = journalFinished
	}
	if err := e.Journal.Save(en); err != nil {
		e.log().Warn("journal write failed", "operation_id", id, "error", err.Error())
	}
}

// ResyncEntries returns the journal entries of the restore and stack operations for the
// Resync frame: the running one, every result not acknowledged, and every hold not yet
// released and reported (StackHoldState). send is the new connection's sender: a result
// produced later goes there.
func (e *Executor) ResyncEntries(send Sender) []*agentv1.JournalEntry {
	e.mu.Lock()
	if send != nil {
		e.latest = send
	}
	e.pruneLocked()
	running := e.running
	kept := slices.Clone(e.kept)
	e.mu.Unlock()

	var out []*agentv1.JournalEntry
	seen := map[string]bool{}
	if e.Journal != nil {
		e.holdMu.Lock()
		entries, _, err := e.Journal.List()
		e.holdMu.Unlock()
		if err != nil {
			e.log().Warn("journal not readable for resync", "error", err.Error())
		}
		slices.Reverse(entries) // newest first
		full := 0
		for _, en := range entries {
			if en.IsBackup() {
				continue
			}
			h := holdOf(en)
			report := !en.Reported || h != nil && h.needsReport(e.now())
			if !report {
				continue
			}
			je := &agentv1.JournalEntry{OperationId: en.OperationID, Type: en.Kind, State: journalRunning}
			if en.OperationID == running {
				seen[en.OperationID] = true
				out = append(out, je)
				continue
			}
			if r, err := en.LoadResult(); err == nil && r != nil && !en.Reported {
				je.State, je.Outcome, je.Detail = journalFinished, r.GetOutcome(), r.GetDetail()
				if full < maxResyncFull {
					je.RestoreResult = r
					full++
				}
			} else if en.Result != nil {
				je.State = journalFinished
			}
			if h != nil {
				je.StackHold = h.state(en)
			}
			seen[en.OperationID] = true
			out = append(out, je)
		}
	}
	if running != "" && !seen[running] {
		out = append(out, &agentv1.JournalEntry{OperationId: running, State: journalRunning})
		seen[running] = true
	}
	for _, k := range kept {
		id := k.result.GetOperationId()
		if seen[id] || e.Journal != nil && e.Journal.Has(id) {
			continue
		}
		out = append(out, &agentv1.JournalEntry{
			OperationId: id, State: journalFinished, Outcome: k.result.GetOutcome(),
			Detail: k.result.GetDetail(), RestoreResult: k.result,
		})
	}
	for _, h := range e.memHoldStates() {
		if !seen[h.GetHoldOperationId()] {
			out = append(out, &agentv1.JournalEntry{OperationId: h.GetHoldOperationId(), Type: TypeStackStop,
				State: journalFinished, StackHold: h})
		}
	}
	return out
}

// AckResult marks the result of id reported (the central stored it): it leaves the Resync.
func (e *Executor) AckResult(id string) {
	e.mu.Lock()
	out := e.kept[:0]
	for _, k := range e.kept {
		if k.result.GetOperationId() != id {
			out = append(out, k)
		}
	}
	e.kept = out
	e.mu.Unlock()
	if e.Logs != nil && e.Logs.Done(id) {
		e.Logs.Forget(id)
	}
	if e.Journal == nil {
		return
	}
	e.holdMu.Lock()
	defer e.holdMu.Unlock()
	en, err := e.Journal.Load(id)
	if err != nil || en.IsBackup() || en.Reported || en.Result == nil {
		return
	}
	en.Reported = true
	if x, ok := e.extension(en.Kind); ok && x.Acknowledged != nil {
		res, err := en.LoadResult()
		if err != nil || res == nil {
			// Not readable: only that it ended stays (no result at all would read as interrupted).
			res = &agentv1.OperationResult{OperationId: id}
		}
		x.Acknowledged(res)
		if err := en.SetResult(res); err != nil {
			e.log().Warn("result not encodable: values left in the journal", "operation_id", id, "error", err.Error())
		}
	}
	if err := e.Journal.Save(en); err != nil {
		e.log().Warn("journal write failed", "operation_id", id, "error", err.Error())
	}
	if err := e.Journal.Prune(); err != nil {
		e.log().Warn("journal prune failed", "error", err.Error())
	}
}

// recoverJournal ends the operations a previous run of the agent left running: their
// result is "failed, interrupted" (the operation's work stopped with the agent). Holds are
// recovered by recoverHolds.
func (e *Executor) recoverJournal() {
	if e.Journal == nil {
		return
	}
	entries, bad, err := e.Journal.List()
	if err != nil {
		e.log().Warn("journal not readable", "error", err.Error())
		return
	}
	for _, b := range bad {
		e.log().Error("journal entry unreadable; kept for inspection", "file", b)
	}
	for _, en := range entries {
		if x, ok := e.extension(en.Kind); ok && x.Revise != nil && en.Result != nil && !en.Reported {
			if res, err := en.LoadResult(); err == nil && res != nil && x.Revise(res) {
				e.journalFinish(en.Kind, res)
			}
		}
		if en.IsBackup() || en.Result != nil || len(en.Hold) > 0 {
			continue
		}
		res := &agentv1.OperationResult{OperationId: en.OperationID,
			Outcome: agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED, Detail: interruptedDetail}
		if x, ok := e.extension(en.Kind); ok {
			x.Interrupted(res)
		} else if en.Kind == TypeStackStop {
			// A stop under an earlier hold (stopHeldAgain): that hold stays and the result names
			// it, so the central can start the stack through it.
			stop := &agentv1.StackStopResult{Failure: agentv1.StackFailure_STACK_FAILURE_STOP}
			if hen, h := e.activeHold(en.StackKey); hen != nil && h.Purpose == purposeRelocate {
				stop = interruptedStop(hen, h)
			}
			res.TypedResult = &agentv1.OperationResult_StackStop{StackStop: stop}
		} else if isStackType(en.Kind) {
			res.TypedResult = &agentv1.OperationResult_StackStart{StackStart: &agentv1.StackStartResult{
				Failure: agentv1.StackFailure_STACK_FAILURE_START}}
		} else {
			setTypedFailure(res, en.Kind, agentv1.RestoreFailure_RESTORE_FAILURE_CANCELLED)
		}
		e.log().Warn("the agent restarted during a restore operation", "operation_id", en.OperationID, "type", en.Kind)
		if e.Logs != nil && res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			e.Logs.Open(en.OperationID)
			e.Logs.Add(en.OperationID, agentv1.LogLevel_LOG_LEVEL_WARN, interruptedDetail)
		}
		e.journalFinish(en.Kind, res)
	}
}

// setTypedFailure gives an interrupted operation an empty typed result of its type.
func setTypedFailure(res *agentv1.OperationResult, opType string, code agentv1.RestoreFailure) {
	switch opType {
	case TypeVolumeCreate:
		res.TypedResult = &agentv1.OperationResult_RestoreVolumeCreate{RestoreVolumeCreate: &agentv1.RestoreVolumeCreateResult{}}
	case TypeNetworkCreate:
		res.TypedResult = &agentv1.OperationResult_RestoreNetworkCreate{RestoreNetworkCreate: &agentv1.RestoreNetworkCreateResult{}}
	case TypeData:
		res.TypedResult = &agentv1.OperationResult_RestoreData{RestoreData: &agentv1.RestoreDataResult{}}
	case TypeDataCheck:
		res.TypedResult = &agentv1.OperationResult_RestoreDataCheck{RestoreDataCheck: &agentv1.RestoreDataResult{}}
	case TypeImagesCheck:
		res.TypedResult = &agentv1.OperationResult_RestoreImagesCheck{RestoreImagesCheck: &agentv1.RestoreImagesCheckResult{}}
	case TypeStackRecreate:
		res.TypedResult = &agentv1.OperationResult_RestoreStackRecreate{RestoreStackRecreate: &agentv1.RestoreStackRecreateResult{}}
	case TypeStackCheck:
		res.TypedResult = &agentv1.OperationResult_RestoreStackCheck{RestoreStackCheck: &agentv1.RestoreStackRecreateResult{}}
	case TypeTest:
		res.TypedResult = &agentv1.OperationResult_RestoreTest{RestoreTest: &agentv1.RestoreTestResult{}}
	case TypeRestartPolicy:
		res.TypedResult = &agentv1.OperationResult_RestoreRestartPolicy{RestoreRestartPolicy: &agentv1.RestoreRestartPolicyResult{}}
	}
	setFailure(res, code)
}

// ---------------------------------------------------------------- logs (integrator note 5)

// logOpen starts the numbered log of an operation; the repository password is withheld
// from every line (last guard: no line is built with it).
func (e *Executor) logOpen(id string, op *agentv1.Operation) {
	if e.Logs == nil {
		return
	}
	var secrets []string
	for _, r := range []*agentv1.RestoreRepository{op.GetRestoreData().GetRepository(), op.GetRestoreDataCheck().GetRepository(),
		op.GetRestoreImagesCheck().GetRepository(), op.GetRestoreStackRecreate().GetRepository(), op.GetRestoreStackCheck().GetRepository(),
		op.GetRestoreTest().GetRepository()} {
		if r.GetPassword() != "" {
			secrets = append(secrets, r.GetPassword())
		}
	}
	if x, ok := e.extension(op.GetType()); ok && x.Secrets != nil {
		for _, s := range x.Secrets(op) {
			if s != "" {
				secrets = append(secrets, s)
			}
		}
	}
	e.Logs.Open(id, secrets...)
}

// logf adds a numbered log line to the running operation (names and codes only).
func (r *run) logf(level agentv1.LogLevel, format string, a ...any) {
	if r.e.Logs == nil {
		return
	}
	r.e.Logs.Add(r.id, level, fmt.Sprintf(format, a...))
}

// Connected is called after Welcome: log lines are resent from the central's acknowledged
// sequence (Welcome.log_acks).
func (e *Executor) Connected(send Sender, logAcks map[string]uint64) {
	e.mu.Lock()
	if send != nil {
		e.latest = send
	}
	e.mu.Unlock()
	if e.Logs != nil {
		if e.Logs.Link != nil {
			e.Logs.Link.Set(send)
		}
		e.Logs.Connected(logAcks)
		e.Logs.Flush()
	}
}

// Disconnected is called when the connection closes: log lines wait for the next one.
func (e *Executor) Disconnected() {
	if e.Logs != nil && e.Logs.Link != nil {
		e.Logs.Link.Set(nil)
	}
}

// AckLogs records a LogAck of a restore or stack operation.
func (e *Executor) AckLogs(id string, seq uint64) {
	if e.Logs != nil {
		e.Logs.Ack(id, seq)
	}
}
