"""Data grants: a node may reach a repository through the data route only while an operation
assigned to it runs on that repository (owner decision of 10 Dec); restore grants are
read-only.

- :func:`create` is called by the stage that sends the operation, in the same transaction that
  marks it ``sent``, inside ``async with granting(repository_id)`` so that it cannot overlap
  the central's maintenance on that repository (:mod:`.locks`). ``expires_at`` is the
  operation's deadline plus :attr:`DataGrant.AFTER_DEADLINE`.
- A grant ends when its operation reaches a final state (hook in
  :func:`ferryway_central.operations.store.transition`), when the node is revoked (at once, P3),
  or when it expires. An operation in "outcome unknown" keeps its grant until ``expires_at``,
  so an agent that lost the channel can finish its upload.
- The permission check (:mod:`.authz`) also requires the operation to be in progress, so a
  grant whose ending was missed is still refused.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Operation, OperationStatus, Stack
from ferryway_central.db.models_destinations import (
    DataGrant,
    GrantEndReason,
    GrantMode,
    Repository,
    RepositoryStatus,
)
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.destinations.locks import LOCKS

IN_PROGRESS = (
    OperationStatus.SENT.value,
    OperationStatus.RUNNING.value,
    OperationStatus.UNKNOWN.value,
)
"""Operation states in which a grant is honoured (``unknown``: until ``expires_at``)."""

END_REASON = {
    OperationStatus.SUCCEEDED.value: GrantEndReason.FINISHED,
    OperationStatus.FAILED.value: GrantEndReason.FINISHED,
    OperationStatus.SKIPPED.value: GrantEndReason.FINISHED,
    OperationStatus.CANCELLED.value: GrantEndReason.CANCELLED,
}
"""Final operation states that end its grants (``unknown`` keeps them)."""

WRITE_TYPES = frozenset({"backup", "migration.copy", "image.export"})
"""Operation types that may write to their stack's repository, always by the stack's node:
stage 6 ``backup``; phase 2 ``migration.copy`` (hot or final copy) and ``image.export``."""

NON_DATA_TYPES = frozenset(
    {
        "inventory",
        "definition.read",
        "stack.size",
        # Stage 10: the restore parent and the children that do not read the repository.
        "restore",
        "stack.stop",
        "stack.start",
        "restore.volume.create",
        "restore.network.create",
        "restore.restart_policy",
        # Phase 2: the migration stretches and the agent operations that do not read it.
        "migration.precopy",
        "migration.switch",
        "migration.return",
        "migration.cleanup",
        "migration.source.check",
        "migration.check",
        "network.address_probe",
        "stack.remove",
    }
)
"""Operation types that never reach a repository: refused for any grant."""

USABLE = (RepositoryStatus.READY.value, RepositoryStatus.CHECK_FAILED.value)
"""Repository states that accept grants: a failed check marks the repository "to verify" and
backups continue (specification, integrity check)."""


@asynccontextmanager
async def granting(repository_id: UUID) -> AsyncIterator[None]:
    """Hold while creating and committing a grant (excludes maintenance)."""
    async with LOCKS.guard(repository_id):
        if LOCKS.in_maintenance(repository_id):
            raise DestinationError(
                "the central is maintaining this repository; try again after the maintenance",
                code="repository_busy",
            )
        yield


async def create(
    db: AsyncSession,
    *,
    operation: Operation,
    repository: Repository,
    mode: GrantMode,
    now: datetime,
    expires_at: datetime | None = None,
) -> DataGrant:
    """A grant for the operation's node on ``repository`` (flushes; the caller commits).
    ``expires_at`` defaults to the operation's deadline plus :attr:`DataGrant.AFTER_DEADLINE`;
    the backup passes its own (delivery deadline, preflight, downtime limit and a margin).

    Refused (``grant_mismatch``) unless the operation is on the repository's stack and its type
    fits the mode: ``write`` only for a backup by the node of that stack; ``read`` for the
    reading types (restore, restore test, migration target: possibly on another node), never
    for the types that do not use a repository."""
    if LOCKS.in_maintenance(repository.id):
        raise DestinationError("the central is maintaining this repository", code="repository_busy")
    if operation.stack_id is None or operation.stack_id != repository.stack_id:
        raise DestinationError(
            "the operation is not on this repository's stack", code="grant_mismatch"
        )
    if operation.type in NON_DATA_TYPES:
        raise DestinationError("this operation does not use a repository", code="grant_mismatch")
    if GrantMode(mode) == GrantMode.WRITE:
        if operation.type not in WRITE_TYPES:
            raise DestinationError("only a backup may write to a repository", code="grant_mismatch")
        stack = await db.get(Stack, repository.stack_id)
        if stack is None or stack.node_id != operation.node_id:
            raise DestinationError(
                "a write grant is only for the node of the repository's stack",
                code="grant_mismatch",
            )
    elif operation.type in WRITE_TYPES:
        raise DestinationError("a backup needs a write grant", code="grant_mismatch")
    if repository.status not in USABLE:
        raise DestinationError("the repository is not ready", code="repository_not_ready")
    grant = DataGrant(
        operation_id=operation.id,
        node_id=operation.node_id,
        repository_id=repository.id,
        mode=GrantMode(mode).value,
        created_at=now,
        expires_at=expires_at or operation.deadline_at + DataGrant.AFTER_DEADLINE,
    )
    db.add(grant)
    await db.flush()
    return grant


def _count(result: object) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)


async def end_for_operation(
    db: AsyncSession, operation_id: UUID, reason: GrantEndReason, now: datetime
) -> int:
    """End the open grants of an operation (caller commits)."""
    return _count(
        await db.execute(
            update(DataGrant)
            .where(DataGrant.operation_id == operation_id, DataGrant.ended_at.is_(None))
            .values(ended_at=now, end_reason=reason.value)
            .execution_options(synchronize_session=False)
        )
    )


async def end_for_status(db: AsyncSession, operation_id: UUID, status: str, now: datetime) -> int:
    """Hook of the operation store: end grants when ``status`` is final (not ``unknown``)."""
    reason = END_REASON.get(status)
    if reason is None:
        return 0
    return await end_for_operation(db, operation_id, reason, now)


async def end_for_node(
    db: AsyncSession, node_id: UUID, reason: GrantEndReason, now: datetime
) -> list[DataGrant]:
    """End every open grant of a node (revocation: the next data request gets 403)."""
    rows = list(
        await db.scalars(
            select(DataGrant).where(DataGrant.node_id == node_id, DataGrant.ended_at.is_(None))
        )
    )
    for row in rows:
        row.ended_at = now
        row.end_reason = reason.value
    await db.flush()
    return rows


async def expire(db: AsyncSession, now: datetime) -> int:
    """Close grants past ``expires_at`` (caller commits)."""
    return _count(
        await db.execute(
            update(DataGrant)
            .where(DataGrant.ended_at.is_(None), DataGrant.expires_at <= now)
            .values(ended_at=now, end_reason=GrantEndReason.EXPIRED.value)
            .execution_options(synchronize_session=False)
        )
    )


def _active(now: datetime):  # type: ignore[no-untyped-def]
    return (
        DataGrant.ended_at.is_(None),
        DataGrant.expires_at > now,
        Operation.status.in_(IN_PROGRESS),
    )


async def active_on_repositories(
    db: AsyncSession, repository_ids: list[UUID], now: datetime
) -> list[tuple[DataGrant, Operation]]:
    """Grants in force on these repositories, with their operations."""
    if not repository_ids:
        return []
    rows = await db.execute(
        select(DataGrant, Operation)
        .join(Operation, Operation.id == DataGrant.operation_id)
        .where(DataGrant.repository_id.in_(repository_ids), *_active(now))
    )
    return [(g, o) for g, o in rows]


async def active_on_destination(
    db: AsyncSession, destination_id: UUID, now: datetime
) -> list[tuple[DataGrant, Operation]]:
    repo_ids = list(
        await db.scalars(select(Repository.id).where(Repository.destination_id == destination_id))
    )
    return await active_on_repositories(db, repo_ids, now)


async def find_for_request(
    db: AsyncSession, node_id: UUID, destination_id: UUID, repository_id: UUID, now: datetime
) -> list[DataGrant]:
    """Grants in force for this node on this repository of this destination."""
    rows = await db.scalars(
        select(DataGrant)
        .join(Operation, Operation.id == DataGrant.operation_id)
        .join(Repository, Repository.id == DataGrant.repository_id)
        .where(
            DataGrant.node_id == node_id,
            DataGrant.repository_id == repository_id,
            Operation.node_id == node_id,
            Repository.destination_id == destination_id,
            *_active(now),
        )
    )
    return list(rows)


async def held_on_repository(db: AsyncSession, repository_id: UUID) -> list[UUID]:
    """Ids of the operations that were granted this repository and are still sent, running or
    "outcome unknown", whatever the state of the grant itself (expired, or ended by a
    revocation). Ids only: DISTINCT over a JSON column fails on PostgreSQL."""
    rows = await db.scalars(
        select(Operation.id)
        .join(DataGrant, DataGrant.operation_id == Operation.id)
        .where(DataGrant.repository_id == repository_id, Operation.status.in_(IN_PROGRESS))
        .distinct()
    )
    return list(rows)
