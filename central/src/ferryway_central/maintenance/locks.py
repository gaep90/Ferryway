"""The repository lock of the central's maintenance: one lock in two layers.

1. Stage 5, in memory (:data:`ferryway_central.destinations.locks.LOCKS`): refused while an
   operation that was granted the repository is sent, running or "outcome unknown" (whatever
   its grant), or while the central itself writes to it; while held, no grant is created.
2. Stage 6, in the database: one exclusive ``resource_locks`` row for the maintenance
   operation, inserted in the transaction that moves it to ``running``. Refused when any row
   exists for the repository (backups hold shared rows, and so does a stage 10 restore parent
   while its children run) or when an operation on the repository is sent, running or unknown.

Both are taken in one critical section (the stage 5 guard): the in-memory checks, then the
repository row lock (``SELECT ... FOR UPDATE``, the same a backup start takes before its
shared row) and the exclusive row, committed, then the in-memory mark. A backup that took its
shared row before is seen and wins; one that comes after finds the exclusive row and waits in
the stage 6 queue. A grant is never refused half-way through a backup's start. Released in
reverse order. A refusal is :class:`BusyError` (``busy`` or ``outcome_unknown``): the job is
deferred, never forced.

With both layers held no node can hold a grant on the repository and no central writer runs on
it, so a restic lock found then is stale (stage 9, "Stale restic locks").
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.backup import model as backup_model
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus
from ferryway_central.db.models_destinations import Repository
from ferryway_central.db.models_operations import LockMode, LockResource, ResourceLock
from ferryway_central.destinations import grants
from ferryway_central.destinations.locks import LOCKS
from ferryway_central.runtime import Runtime

RESTORE_PARENT = "restore"


class BusyError(Exception):
    """The repository is in use; ``reason`` is ``busy`` or ``outcome_unknown``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _sqlite_busy(err: OperationalError) -> bool:
    """SQLite's "database is locked": another transaction writes (a backup start that waits for
    the stage 5 guard while holding its transaction). Only this one; any other database error
    (PostgreSQL down, for one) is a real failure."""
    return "database is locked" in str(err.orig)


async def _layer2_free(db: AsyncSession, repository_id: UUID, operation_id: UUID) -> str | None:
    held = await db.scalars(
        select(ResourceLock).where(
            ResourceLock.resource_type == LockResource.REPOSITORY.value,
            ResourceLock.resource_id == repository_id,
            ResourceLock.operation_id != operation_id,
        )
    )
    if list(held):
        return "busy"
    unknown = await db.scalar(
        select(func.count())
        .select_from(Operation)
        .where(
            Operation.repository_id == repository_id,
            Operation.status == OperationStatus.UNKNOWN.value,
            Operation.node_id.is_not(None),
        )
    )
    if unknown:
        return "outcome_unknown"
    in_flight = await db.scalar(
        select(func.count())
        .select_from(Operation)
        .where(
            Operation.repository_id == repository_id,
            Operation.status.in_(backup_model.IN_FLIGHT),
            Operation.node_id.is_not(None),
            # A stage 10 restore parent protects its copy by its shared row while its children
            # run; waiting for Portainer it holds none, and maintenance may run (its copy is
            # kept as in use).
            Operation.type != RESTORE_PARENT,
        )
    )
    return "busy" if in_flight else None


async def repository_problem(
    db: AsyncSession, repository_id: UUID, operation_id: UUID
) -> str | None:
    """The database layer's verdict for ``operation_id`` taking the repository alone (rows of
    other operations, operations in flight or "outcome unknown"): ``busy``,
    ``outcome_unknown`` or None. Used by the destination change, which holds two
    repositories."""
    return await _layer2_free(db, repository_id, operation_id)


@asynccontextmanager
async def hold(
    runtime: Runtime,
    repository_id: UUID,
    operation_id: UUID,
    *,
    on_taken: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> AsyncIterator[None]:
    """Hold the repository for ``operation_id`` (see the module doc). ``on_taken`` runs in the
    transaction that inserts the exclusive row (it moves the operation to ``running``)."""
    async with LOCKS.guard(repository_id):
        if LOCKS.in_maintenance(repository_id) or LOCKS.has_writers(repository_id):
            raise BusyError("busy")
        try:
            await _take(runtime, repository_id, operation_id, on_taken)
        except OperationalError as err:
            # SQLite: a backup start holds the write transaction and waits for the guard held
            # here; after the busy timeout this side gives way and the job is deferred.
            if _sqlite_busy(err):
                raise BusyError("busy") from None
            raise
        LOCKS.mark(repository_id)
    try:
        yield
    finally:
        try:
            async with runtime.session_factory() as db:
                await db.execute(
                    delete(ResourceLock).where(
                        ResourceLock.operation_id == operation_id,
                        ResourceLock.resource_id == repository_id,
                    )
                )
                await db.commit()
        finally:
            LOCKS.release(repository_id)
            await wake_backups(runtime, repository_id)


async def _take(
    runtime: Runtime,
    repository_id: UUID,
    operation_id: UUID,
    on_taken: Callable[[AsyncSession], Awaitable[None]] | None,
) -> None:
    """The database layer of :func:`hold` (called inside the stage 5 guard)."""
    async with runtime.session_factory() as db:
        held = await grants.held_on_repository(db, repository_id)
        if held:
            statuses = set(await db.scalars(select(Operation.status).where(Operation.id.in_(held))))
            raise BusyError(
                "outcome_unknown" if OperationStatus.UNKNOWN.value in statuses else "busy"
            )
        await db.execute(
            select(Repository.id).where(Repository.id == repository_id).with_for_update()
        )
        problem = await _layer2_free(db, repository_id, operation_id)
        if problem is not None:
            await db.rollback()
            raise BusyError(problem)
        db.add(
            ResourceLock(
                resource_type=LockResource.REPOSITORY.value,
                resource_id=repository_id,
                operation_id=operation_id,
                mode=LockMode.EXCLUSIVE.value,
                acquired_at=utcnow(),
            )
        )
        if on_taken is not None:
            await on_taken(db)
        await db.commit()


async def wake_backups(runtime: Runtime, _repository_id: UUID) -> None:
    """Backups that found the exclusive row wait in the stage 6 queue: look at their node."""
    if runtime.backups is None:
        return
    async with runtime.session_factory() as db:
        nodes = set(
            await db.scalars(
                select(Operation.node_id).where(
                    Operation.type == backup_model.TYPE_BACKUP,
                    Operation.status == OperationStatus.PENDING.value,
                    Operation.node_id.is_not(None),
                )
            )
        )
    for node_id in nodes:
        if node_id is not None:
            runtime.backups.kick(node_id)
