"""Shared helpers of the maintenance steps: check-state rows, operation steps and log lines,
the stale-lock procedure, audit entries."""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.clock import utcnow
from ferryway_central.db.models_maintenance import RepositoryCheckState
from ferryway_central.db.models_operations import OperationLog, OperationStep, StepState
from ferryway_central.maintenance import restic as mr
from ferryway_central.runtime import Runtime

REPOSITORY_PREFIX = "repository:"
CATALOG_PREFIX = "catalog:"
PORTAINER_PREFIX = "portainer:"


def repository_target(repository_id: UUID) -> str:
    return f"{REPOSITORY_PREFIX}{repository_id}"


def catalog_target(destination_id: UUID) -> str:
    return f"{CATALOG_PREFIX}{destination_id}"


def portainer_target(instance_id: UUID, destination_id: UUID) -> str:
    """The configuration backups of a Portainer instance on a destination (without the ids'
    dashes: the column holds 80 characters)."""
    return f"{PORTAINER_PREFIX}{instance_id.hex}:{destination_id.hex}"


async def check_state(
    db: AsyncSession, target: str, *, destination_id: UUID, repository_id: UUID | None = None
) -> RepositoryCheckState:
    """The target's row, created when missing (flushes; the caller commits)."""
    row = await db.get(RepositoryCheckState, target)
    if row is None:
        row = RepositoryCheckState(
            target=target,
            repository_id=repository_id,
            destination_id=destination_id,
            check_subset_next=1,
            subsets_done=0,
            unlock_needed=False,
        )
        db.add(row)
        await db.flush()
    return row


@dataclass
class StepResult:
    """Outcome of one maintenance step. ``outcome``: ``done``, ``passed``, ``errors``,
    ``not_run``, ``failed``, ``skipped`` or ``refused``; ``reason`` a fixed code; ``detail``
    ids and counts only."""

    outcome: str
    reason: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.outcome in ("done", "passed")


async def log_line(db: AsyncSession, operation_id: UUID | None, level: str, text: str) -> None:
    """A log line of the runner's own (never restic text, paths or environment values)."""
    if operation_id is None:
        return
    seq = await db.scalar(
        select(func.max(OperationLog.seq)).where(OperationLog.operation_id == operation_id)
    )
    db.add(
        OperationLog(
            operation_id=operation_id,
            seq=int(seq or 0) + 1,
            at=utcnow(),
            level=level,
            text=text[:1024],
        )
    )
    await db.flush()


async def set_step(
    db: AsyncSession,
    operation_id: UUID,
    name: str,
    position: int,
    state: StepState,
    message: str | None = None,
) -> None:
    row = await db.scalar(
        select(OperationStep).where(
            OperationStep.operation_id == operation_id, OperationStep.name == name
        )
    )
    now = utcnow()
    if row is None:
        row = OperationStep(operation_id=operation_id, name=name, position=position)
        db.add(row)
    row.state = state.value
    if state == StepState.RUNNING and row.started_at is None:
        row.started_at = now
    if state in (StepState.DONE, StepState.FAILED, StepState.SKIPPED):
        row.started_at = row.started_at or now
        row.finished_at = now
    if message is not None:
        row.message = message[:512]
    await db.flush()


async def audit_system(
    runtime: Runtime, action: str, target: str, detail: dict[str, Any], *, ok: bool = True
) -> None:
    async with runtime.session_factory() as db:
        await audit.record(
            db,
            action=action,
            outcome="success" if ok else "failure",
            target=target,
            detail=detail,
        )
        await db.commit()


async def run_with_unlock(
    runtime: Runtime,
    cmd: mr.Command,
    target: str,
    *args: str,
    timeout: float,
    operation_id: UUID | None = None,
) -> mr.Result:
    """Run a command that takes restic's lock. On exit 11 the lock is stale (both layers of the
    central's lock are held: no node and no central writer is on the repository), so
    ``unlock --remove-all`` runs and the command is tried once more (specification: remove it
    only when nothing runs on the repository, then retry once)."""
    result = await mr.run(cmd, *args, timeout=timeout)
    if result.code != mr.EXIT_LOCKED or result.timed_out:
        return result
    unlocked = await unlock(runtime, cmd, target, operation_id, reason="locked")
    if not unlocked:
        return result
    return await mr.run(cmd, *args, timeout=timeout)


async def unlock(
    runtime: Runtime,
    cmd: mr.Command,
    target: str,
    operation_id: UUID | None,
    *,
    reason: str,
) -> bool:
    result = await mr.run(cmd, "unlock", "--remove-all", timeout=mr.UNLOCK_TIMEOUT)
    ok = result.code == 0 and not result.timed_out
    await audit_system(
        runtime,
        "maintenance.unlock",
        target,
        {"operation": str(operation_id) if operation_id else None, "reason": reason},
        ok=ok,
    )
    if operation_id is not None:
        async with runtime.session_factory() as db:
            await log_line(
                db,
                operation_id,
                "info" if ok else "warn",
                "removed a stale restic lock" if ok else "a stale restic lock could not be removed",
            )
            await db.commit()
    return ok
