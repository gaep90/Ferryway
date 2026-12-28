"""Choosing, removing and promoting the second destination of a stack. Everything here runs in the
caller's transaction; the caller commits."""

from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Operation, OperationStatus, Stack
from ferryway_central.db.models_destinations import Destination, Repository, StackDestination
from ferryway_central.db.models_migration import FINAL_STATES, StackMigration
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy
from ferryway_central.db.models_seconds import StackSecondDestination
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.moves import service as moves
from ferryway_central.restores.model import TYPE_RESTORE
from ferryway_central.seconds.service import TYPE_SECOND, missing_copies

UNFINISHED = tuple(s.value for s in (*OperationStatus.open(), OperationStatus.UNKNOWN))


async def is_second(db: AsyncSession, stack_id: UUID, destination_id: UUID) -> bool:
    link = await db.get(StackSecondDestination, stack_id)
    return link is not None and link.destination_id == destination_id


async def stacks_using(db: AsyncSession, destination_id: UUID) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(StackSecondDestination)
            .join(Stack, Stack.id == StackSecondDestination.stack_id)
            .where(
                StackSecondDestination.destination_id == destination_id,
                Stack.deleted_at.is_(None),
            )
        )
        or 0
    )


async def running(db: AsyncSession, stack_id: UUID) -> UUID | None:
    found: UUID | None = await db.scalar(
        select(Operation.id)
        .where(
            Operation.type == TYPE_SECOND,
            Operation.stack_id == stack_id,
            Operation.status.in_(moves.OPEN),
        )
        .limit(1)
    )
    return found


async def missing_there(db: AsyncSession, stack_id: UUID) -> list[BackupCopy]:
    """Copies of the main destination that the second one lacks, newest first."""
    main = await db.get(StackDestination, stack_id)
    second = await db.get(StackSecondDestination, stack_id)
    if main is None or second is None:
        return []
    source = await moves.repository_of(db, stack_id, main.destination_id)
    if source is None:
        return []
    target = await moves.repository_of(db, stack_id, second.destination_id)
    return await missing_copies(db, source.id, target.id if target else None)


async def _not_running(db: AsyncSession, stack_id: UUID) -> None:
    if await running(db, stack_id) is not None:
        raise DestinationError(
            "copies are being written to the second destination; wait or cancel that operation",
            code="second_copy_running",
        )


async def choose(db: AsyncSession, stack_id: UUID, destination_id: UUID) -> None:
    dest = await db.get(Destination, destination_id)
    if dest is None:
        raise DestinationError("destination not found", code="not_found", status=404)
    if not dest.enabled:
        raise DestinationError("the destination is disabled", code="destination_disabled")
    main = await db.get(StackDestination, stack_id, with_for_update=True)
    if main is None:
        raise DestinationError("choose the main destination first", code="no_main_destination")
    if main.destination_id == destination_id:
        raise DestinationError(
            "this is the stack's main destination; choose another one", code="same_destination"
        )
    if await moves.open_change(db, stack_id) is not None:
        raise DestinationError(
            "a destination change of this stack is in progress", code="destination_change_running"
        )
    link = await db.get(StackSecondDestination, stack_id, with_for_update=True)
    if link is None:
        db.add(StackSecondDestination(stack_id=stack_id, destination_id=destination_id))
    elif link.destination_id != destination_id:
        await _not_running(db, stack_id)
        await db.delete(link)
        await db.flush()
        db.add(StackSecondDestination(stack_id=stack_id, destination_id=destination_id))


async def remove(db: AsyncSession, stack_id: UUID) -> UUID:
    """Unlink it; its copies stay listed and restorable. The destination it was."""
    link = await db.get(StackSecondDestination, stack_id, with_for_update=True)
    if link is None:
        raise DestinationError("the stack has no second destination", code="no_second")
    await _not_running(db, stack_id)
    destination_id = link.destination_id
    await db.delete(link)
    return destination_id


async def promote(db: AsyncSession, stack_id: UUID, requested_by: str) -> Operation:
    """The second destination becomes the main one; the old main keeps its copies and is no
    longer linked. Nothing is read from it: it may be lost."""
    main = await db.get(StackDestination, stack_id, with_for_update=True)
    link = await db.get(StackSecondDestination, stack_id, with_for_update=True)
    if link is None or main is None:
        raise DestinationError("the stack has no second destination", code="no_second")
    dest = await db.get(Destination, link.destination_id)
    if dest is None or not dest.enabled:
        raise DestinationError("the destination is disabled", code="destination_disabled")
    await _not_running(db, stack_id)
    if await moves.open_change(db, stack_id) is not None:
        raise DestinationError(
            "a destination change of this stack is in progress", code="destination_change_running"
        )
    if await db.scalar(
        select(Operation.id).where(
            Operation.stack_id == stack_id,
            Operation.type == TYPE_RESTORE,
            Operation.status.in_(UNFINISHED),
        )
    ):
        raise DestinationError(
            "a restore of this stack is in progress; change the destination when it has finished",
            code="restore_in_progress",
        )
    if await db.scalar(
        select(StackMigration.id).where(
            StackMigration.stack_id == stack_id, StackMigration.state.notin_(FINAL_STATES)
        )
    ):
        raise DestinationError(
            "a migration of this stack is open; change the destination when it has finished",
            code="migration_open",
        )
    target = await moves.repository_of(db, stack_id, link.destination_id)
    if target is None or not await moves.live_copies(db, target.id):
        raise DestinationError(
            "the second destination has no copy of this stack yet", code="second_empty"
        )
    source = await moves.repository_of(db, stack_id, main.destination_id)
    kept = len(await moves.live_copies(db, source.id)) if source is not None else 0
    op = await moves.record_keep(
        db,
        stack_id=stack_id,
        from_destination_id=main.destination_id,
        to_destination_id=link.destination_id,
        repository_id=source.id if source is not None else target.id,
        copies=kept,
        requested_by=requested_by,
    )
    await _swap_origins(db, target.id)
    main.destination_id = link.destination_id
    await db.delete(link)
    return op


async def _swap_origins(db: AsyncSession, repository_id: UUID) -> None:
    """The copies of the new main repository become the originals, and their counterparts
    elsewhere the copies of them: a backup stays one line, and the old main destination can be
    chosen as the second one later without copying everything again."""
    rows = list(
        await db.execute(
            select(BackupCopy.id, BackupCopy.origin_copy_id).where(
                BackupCopy.repository_id == repository_id, BackupCopy.origin_copy_id.is_not(None)
            )
        )
    )
    for new_id, old_id in rows:
        await db.execute(
            update(BackupCopy)
            .where(
                (BackupCopy.id == old_id) | (BackupCopy.origin_copy_id == old_id),
                BackupCopy.id != new_id,
            )
            .values(origin_copy_id=new_id)
        )
    await db.execute(
        update(BackupCopy)
        .where(BackupCopy.repository_id == repository_id)
        .values(origin_copy_id=None)
    )


async def same_backup(db: AsyncSession, copy: BackupCopy) -> list[BackupCopy]:
    """``copy`` and its other live places on the stack's two destinations: a pin holds in both."""
    key = copy.origin_copy_id or copy.id
    links = [
        link.destination_id
        for link in (
            await db.get(StackDestination, copy.stack_id),
            await db.get(StackSecondDestination, copy.stack_id),
        )
        if link is not None
    ]
    others = await db.scalars(
        select(BackupCopy)
        .join(Repository, Repository.id == BackupCopy.repository_id)
        .where(
            (BackupCopy.id == key) | (BackupCopy.origin_copy_id == key),
            BackupCopy.id != copy.id,
            BackupCopy.status.in_(LIVE_COPY_STATES),
            Repository.destination_id.in_(links),
        )
        .with_for_update(of=BackupCopy)
    )
    return [copy, *others]
