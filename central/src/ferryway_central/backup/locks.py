"""Central locks (specification "Pianificazione", blocchi): one long operation per node
(exclusive node lock); on a repository, backups and restores share the lock and prune and
check take it alone. A lock is released only when its operation reaches a final state (an
operation with an unknown outcome keeps its locks). The single central instance (stage 2
lease) and the per-node dispatch lock serialise acquisitions; the unique constraint guards
against taking the same lock twice.

A repository lock is taken under ``SELECT ... FOR UPDATE`` on the repository row (PostgreSQL;
SQLite serialises writers anyway), the row the stage 9 maintenance lock
(:func:`ferryway_central.maintenance.locks.hold`) and the stage 6 stale-lock removal take
before their exclusive row: a shared row of a backup or a stage 10 restore and their exclusive
row are never inserted side by side."""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import Repository
from ferryway_central.db.models_operations import LockMode, LockResource, ResourceLock


async def holders(
    db: AsyncSession, resource: LockResource, resource_id: UUID
) -> list[ResourceLock]:
    return list(
        await db.scalars(
            select(ResourceLock).where(
                ResourceLock.resource_type == resource.value,
                ResourceLock.resource_id == resource_id,
            )
        )
    )


def _free(held: list[ResourceLock], operation_id: UUID, mode: LockMode) -> bool:
    others = [lock for lock in held if lock.operation_id != operation_id]
    if mode == LockMode.EXCLUSIVE:
        return not others
    return all(lock.mode == LockMode.SHARED.value for lock in others)


async def try_acquire(
    db: AsyncSession,
    operation_id: UUID,
    wanted: list[tuple[LockResource, UUID, LockMode]],
    *,
    lock_rows: bool = True,
) -> bool:
    """Take every lock of ``wanted`` or none (caller commits). Locks the operation already
    holds count as taken. Repository rows are locked first (module docstring).

    ``lock_rows=False`` is only for a caller that creates a grant on the repository in the same
    transaction: it then waits for the stage 5 guard, which maintenance takes *before* the
    repository row, so holding the row there could deadlock (one side waits on an asyncio lock,
    PostgreSQL cannot see it). The grant made and committed under the guard excludes
    maintenance instead (refused once the repository is marked, and maintenance refuses a held
    grant)."""
    repositories = sorted(
        {rid for resource, rid, _ in wanted if resource == LockResource.REPOSITORY}, key=str
    )
    if repositories and lock_rows:
        await db.execute(
            select(Repository.id)
            .where(Repository.id.in_(repositories))
            .order_by(Repository.id)
            .with_for_update()
        )
    plan: list[tuple[LockResource, UUID, LockMode]] = []
    for resource, resource_id, mode in wanted:
        held = await holders(db, resource, resource_id)
        if not _free(held, operation_id, mode):
            return False
        if not any(lock.operation_id == operation_id for lock in held):
            plan.append((resource, resource_id, mode))
    now = utcnow()
    for resource, resource_id, mode in plan:
        db.add(
            ResourceLock(
                resource_type=resource.value,
                resource_id=resource_id,
                operation_id=operation_id,
                mode=mode.value,
                acquired_at=now,
            )
        )
    await db.flush()
    return True


async def release(
    db: AsyncSession,
    operation_id: UUID,
    resource: LockResource | None = None,
    resource_id: UUID | None = None,
) -> None:
    stmt = delete(ResourceLock).where(ResourceLock.operation_id == operation_id)
    if resource is not None:
        stmt = stmt.where(ResourceLock.resource_type == resource.value)
    if resource_id is not None:
        stmt = stmt.where(ResourceLock.resource_id == resource_id)
    await db.execute(stmt)


async def held_by(db: AsyncSession, operation_id: UUID) -> list[ResourceLock]:
    return list(
        await db.scalars(select(ResourceLock).where(ResourceLock.operation_id == operation_id))
    )
