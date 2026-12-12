"""The integrity check of one target (stage 9 design, "Integrity check", Resolved 13 and 14).

``restic check`` runs on the central, straight against the destination (never through a node),
after a ``cat config`` probe with a 2-minute timeout: against a destination that does not answer
restic keeps retrying for minutes (check M3), and the probe keeps such a destination from
holding the lock until the check timeout. Each run reads one rotating subset of the data
(``--read-data-subset=n/8``), so every repository is read in full in 8 weeks; "read all data"
reads everything.

Outcomes (restic 0.20.0, check M3):

==========================================  ============================================
restic result                               outcome (reason)
==========================================  ============================================
exit 0, summary with ``num_errors`` 0       ``passed``
exit 1, summary with ``num_errors`` > 0     ``errors`` (``check_errors``)
exit 10 (probe or check)                    ``errors`` (``repository_missing``)
exit 12 (probe or check)                    ``errors`` (``password_mismatch``)
exit 11 twice (one unlock in between)       ``not_run`` (``locked``)
another exit without a summary              ``errors`` (``check_aborted``)
probe failed, timeout                       ``not_run`` (``unreachable``, ``timeout``)
==========================================  ============================================

Only ``passed`` advances the rotation: the next check reruns a failing subset, so the alert
resolves only once that data reads correctly. A repository with ``errors`` is "to verify"
(``check_failed``); backups go on (stage 5 grants accept it).
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from ferryway_central import settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import Repository, RepositoryStatus
from ferryway_central.db.models_maintenance import CheckOutcome, RepositoryCheckState
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.maintenance.settings import CHECK_SUBSETS
from ferryway_central.runtime import Runtime

MAX_BROKEN_PACKS = 20
log = logging.getLogger(__name__)


@dataclass
class Classified:
    outcome: CheckOutcome
    reason: str | None
    num_errors: int | None = None
    broken_packs: list[str] = field(default_factory=list)
    message: str | None = None


def summary_of(result: mr.Result) -> dict[str, Any] | None:
    found: dict[str, Any] | None = None
    for line in result.lines():
        if line.get("message_type") == "summary":
            found = line
    return found


def classify(result: mr.Result, hidden: list[str]) -> Classified:
    """Resolved 13 (see the module doc)."""
    if result.timed_out:
        return Classified(CheckOutcome.NOT_RUN, "timeout")
    if result.code == mr.EXIT_MISSING:
        return Classified(CheckOutcome.ERRORS, "repository_missing")
    if result.code == mr.EXIT_WRONG_PASSWORD:
        return Classified(CheckOutcome.ERRORS, "password_mismatch")
    if result.code == mr.EXIT_LOCKED:
        return Classified(CheckOutcome.NOT_RUN, "locked")
    summary = summary_of(result)
    if summary is not None:
        raw_errors = summary.get("num_errors")
        num_errors = raw_errors if isinstance(raw_errors, int) and raw_errors >= 0 else None
        packs = [str(p)[:64] for p in (summary.get("broken_packs") or []) if isinstance(p, str)][
            :MAX_BROKEN_PACKS
        ]
        if result.code == 0 and not num_errors:
            return Classified(CheckOutcome.PASSED, None, 0)
        return Classified(CheckOutcome.ERRORS, "check_errors", num_errors, packs)
    if result.code == 0:
        return Classified(CheckOutcome.PASSED, None, 0)
    return Classified(CheckOutcome.ERRORS, "check_aborted", None, [], mr.safe_line(result, hidden))


def advance(row: RepositoryCheckState, subset: int | None, of: int, now: datetime) -> None:
    """Rotation after a passing check of ``subset`` (None: all data was read)."""
    if subset is None:
        row.last_full_read_at = now
        row.subsets_done = 0
        row.check_subset_next = 1
        row.cycle_started_at = now
        return
    if row.subsets_done == 0:
        row.cycle_started_at = now
    row.subsets_done = (row.subsets_done or 0) | (1 << (subset - 1))
    row.check_subset_next = subset % of + 1
    if row.subsets_done == (1 << of) - 1:
        row.last_full_read_at = now
        row.subsets_done = 0


def subsets_in_cycle(row: RepositoryCheckState) -> int:
    """How many subsets passed in the current cycle ("full read in progress: k of 8")."""
    return bin(row.subsets_done or 0).count("1")


def _cycle_of(row: RepositoryCheckState) -> int | None:
    detail = row.last_check_detail or {}
    value = detail.get("of")
    return value if isinstance(value, int) else None


async def check_target(
    runtime: Runtime,
    ref: TargetRef,
    cmd: mr.Command,
    *,
    now: datetime,
    read_all: bool = False,
    timeout: float,
    operation_id: UUID | None = None,
) -> st.StepResult:
    """Probe, check, classify, record, alert (see the module doc)."""
    async with runtime.session_factory() as db:
        row = await st.check_state(
            db, ref.target, destination_id=ref.destination_id, repository_id=ref.repository_id
        )
        of = await settings_store.get(db, CHECK_SUBSETS)
        previous_of = _cycle_of(row)
        if previous_of is not None and previous_of != of:
            # A new number of subsets starts every cycle again.
            row.subsets_done = 0
            row.check_subset_next = 1
        if not 1 <= row.check_subset_next <= of:
            row.check_subset_next = 1
        subset = None if read_all else row.check_subset_next
        needs_unlock = row.unlock_needed
        await db.commit()
    if needs_unlock and await st.unlock(
        runtime, cmd, ref.target, operation_id, reason="interrupted"
    ):
        async with runtime.session_factory() as db:
            row = await st.check_state(db, ref.target, destination_id=ref.destination_id)
            row.unlock_needed = False
            await db.commit()

    # ``--no-lock``: a stale exclusive lock (exit 11) must not read as "unreachable"; the check
    # below clears it (stage 5 probes the same way).
    probe = await mr.run(cmd, "cat", "config", "--json", "--no-lock", timeout=mr.PROBE_TIMEOUT)
    started = utcnow()
    if probe.code in (mr.EXIT_MISSING, mr.EXIT_WRONG_PASSWORD):
        verdict = classify(probe, cmd.hidden)
    elif probe.code != 0 or probe.timed_out:
        verdict = Classified(CheckOutcome.NOT_RUN, "timeout" if probe.timed_out else "unreachable")
    else:
        args = ["check", "--json"]
        args.append("--read-data" if subset is None else f"--read-data-subset={subset}/{of}")
        result = await st.run_with_unlock(
            runtime, cmd, ref.target, *args, timeout=timeout, operation_id=operation_id
        )
        verdict = classify(result, cmd.hidden)
    duration = (utcnow() - started).total_seconds()
    detail: dict[str, Any] = {
        "outcome": verdict.outcome.value,
        "reason": verdict.reason,
        "num_errors": verdict.num_errors,
        "broken_packs": verdict.broken_packs,
        "subset": subset,
        "of": of,
        "read_all": subset is None,
        "duration_s": round(duration, 1),
    }
    if verdict.message:
        # Restic's own text may name the destination's folders: server log only.
        log.warning("check of %s aborted: %s", ref.target, verdict.message)
    hook = runtime.maintenance_alerts
    async with runtime.session_factory() as db:
        row = await st.check_state(db, ref.target, destination_id=ref.destination_id)
        if verdict.outcome != CheckOutcome.NOT_RUN:
            row.last_check_at = now
        row.last_check_outcome = verdict.outcome.value
        row.last_check_detail = detail
        if verdict.reason == "timeout":
            row.unlock_needed = True
        if verdict.outcome == CheckOutcome.PASSED:
            advance(row, subset, of, now)
        repo = await db.get(Repository, ref.repository_id) if ref.repository_id else None
        if repo is not None and verdict.outcome != CheckOutcome.NOT_RUN:
            repo.last_check_at = now
            result_now = dict(repo.last_check_result or {})  # a new dict: the change is saved
            result_now["ok"] = verdict.outcome == CheckOutcome.PASSED
            result_now["detail"] = verdict.reason or "passed"
            result_now["check"] = {
                "outcome": verdict.outcome.value,
                "reason": verdict.reason,
                "num_errors": verdict.num_errors,
                "subset": subset,
                "of": of,
            }
            repo.last_check_result = result_now
            if verdict.outcome == CheckOutcome.PASSED:
                if repo.status == RepositoryStatus.CHECK_FAILED.value:
                    repo.status = RepositoryStatus.READY.value
            elif verdict.reason == "repository_missing":
                repo.status = RepositoryStatus.MISSING.value
            elif verdict.reason == "password_mismatch":
                repo.status = RepositoryStatus.PASSWORD_MISMATCH.value
            else:
                repo.status = RepositoryStatus.CHECK_FAILED.value
        if verdict.outcome == CheckOutcome.ERRORS:
            await hook.integrity_check_failed(
                db,
                ref,
                reason=verdict.reason or "check_errors",
                num_errors=verdict.num_errors,
                operation_id=operation_id,
            )
        elif verdict.outcome == CheckOutcome.PASSED:
            await hook.integrity_check_passed(db, ref)
        await st.log_line(
            db,
            operation_id,
            "info" if verdict.outcome == CheckOutcome.PASSED else "error",
            _line(verdict, subset, of),
        )
        await db.commit()
    await st.audit_system(
        runtime,
        "maintenance.check",
        ref.target,
        {
            "operation": str(operation_id) if operation_id else None,
            "outcome": verdict.outcome.value,
            "reason": verdict.reason,
            "num_errors": verdict.num_errors,
            "subset": subset,
            "of": of,
        },
        ok=verdict.outcome != CheckOutcome.ERRORS,
    )
    return st.StepResult(verdict.outcome.value, verdict.reason, detail)


def _line(verdict: Classified, subset: int | None, of: int) -> str:
    part = "all data" if subset is None else f"data subset {subset}/{of}"
    if verdict.outcome == CheckOutcome.PASSED:
        return f"check passed ({part})"
    if verdict.outcome == CheckOutcome.ERRORS:
        count = f", {verdict.num_errors} errors" if verdict.num_errors is not None else ""
        return f"check found problems ({part}: {verdict.reason}{count})"
    return f"check not run ({verdict.reason})"
