"""Prune of one repository (stage 9 design, "Prune").

Runs only in a window job or as an administrator's "prune now". It is skipped on a repository
that is to verify or broken (``check_failed``, ``missing``, ``password_mismatch``,
``unreachable``: repacking a damaged repository can lose more data) unless the administrator
forces it, and on a destination that is disabled or failing. Interrupted copies leave
unreferenced packs that only prune removes (stage 6 B6), so it runs every week even when forget
removed nothing. restic's default ``--max-unused 5%`` applies.

A timeout stops restic (SIGINT, then SIGKILL after 15 s): ``failed`` (``timeout``) and the next
command first runs ``unlock --remove-all``. Exit 11 follows the stale-lock procedure.
"""

from datetime import datetime
from uuid import UUID

from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import (
    Destination,
    DestinationStatus,
    Repository,
    RepositoryStatus,
)
from ferryway_central.db.models_maintenance import PruneOutcome
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import state as st
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.runtime import Runtime

NOT_PRUNED = (
    RepositoryStatus.CHECK_FAILED.value,
    RepositoryStatus.MISSING.value,
    RepositoryStatus.PASSWORD_MISMATCH.value,
    RepositoryStatus.UNREACHABLE.value,
)


async def skip_reason(runtime: Runtime, repository_id: UUID, *, force: bool) -> str | None:
    async with runtime.session_factory() as db:
        repo = await db.get(Repository, repository_id)
        if repo is None:
            return "not_found"
        destination = await db.get(Destination, repo.destination_id)
    if destination is None or not destination.enabled:
        return "destination_disabled"
    if destination.status == DestinationStatus.FAILING.value:
        return "destination_failing"
    forced = force and repo.status == RepositoryStatus.CHECK_FAILED.value
    if repo.status in NOT_PRUNED and not forced:
        return repo.status
    return None


async def prune_repository(
    runtime: Runtime,
    ref: TargetRef,
    cmd: mr.Command,
    *,
    now: datetime,
    timeout: float,
    force: bool = False,
    operation_id: UUID | None = None,
) -> st.StepResult:
    assert ref.repository_id is not None
    reason = await skip_reason(runtime, ref.repository_id, force=force)
    started = utcnow()
    exit_code: int | None = None
    if reason is not None:
        outcome, result_reason = PruneOutcome.SKIPPED, reason
    else:
        result = await st.run_with_unlock(
            runtime, cmd, ref.target, "prune", timeout=timeout, operation_id=operation_id
        )
        if result.timed_out:
            outcome, result_reason = PruneOutcome.FAILED, "timeout"
        elif result.code == mr.EXIT_LOCKED:
            outcome, result_reason = PruneOutcome.FAILED, "locked"
        elif result.code == mr.EXIT_MISSING:
            outcome, result_reason = PruneOutcome.FAILED, "repository_missing"
        elif result.code == mr.EXIT_WRONG_PASSWORD:
            outcome, result_reason = PruneOutcome.FAILED, "password_mismatch"
        elif result.code != 0:
            outcome, result_reason = PruneOutcome.FAILED, "prune_failed"
        else:
            outcome, result_reason = PruneOutcome.DONE, None
        exit_code = result.code
    detail: dict[str, object] = {
        "outcome": outcome.value,
        "reason": result_reason,
        "duration_s": round((utcnow() - started).total_seconds(), 1),
        "forced": force,
    }
    if reason is None:
        detail["exit_code"] = exit_code
    async with runtime.session_factory() as db:
        row = await st.check_state(
            db, ref.target, destination_id=ref.destination_id, repository_id=ref.repository_id
        )
        row.last_prune_at = now
        row.last_prune_outcome = outcome.value
        row.last_prune_detail = detail
        if result_reason == "timeout":
            row.unlock_needed = True
        await st.log_line(
            db,
            operation_id,
            "info" if outcome != PruneOutcome.FAILED else "error",
            f"prune {outcome.value}" + (f" ({result_reason})" if result_reason else ""),
        )
        await db.commit()
    await st.audit_system(
        runtime,
        "maintenance.prune",
        ref.target,
        {
            "operation": str(operation_id) if operation_id else None,
            "outcome": outcome.value,
            "reason": result_reason,
            "forced": force,
        },
        ok=outcome != PruneOutcome.FAILED,
    )
    return st.StepResult(outcome.value, result_reason, detail)
