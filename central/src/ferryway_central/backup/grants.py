"""Data grants of a backup, over stage 5's grants (:mod:`ferryway_central.destinations.grants`).

The backup creates a write grant just before its frame is sent, inside
:func:`granting` (which excludes the central's maintenance of the repository), and ends it on
the result, a cancel, a close or a rejection. Stage 5 also ends grants when an operation
reaches a final state through :func:`ferryway_central.operations.store.transition`, when the
node is revoked and when they expire. Every function works inside the caller's transaction.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.backup.storage import StorageError
from ferryway_central.db.models import Operation
from ferryway_central.db.models_destinations import (
    DataGrant,
    GrantEndReason,
    GrantMode,
    Repository,
)
from ferryway_central.destinations import grants as data_grants
from ferryway_central.destinations.errors import DestinationError

PREFLIGHT = timedelta(minutes=2)
MARGIN = timedelta(minutes=10)


def backup_expiry(
    delivery_deadline: datetime, hot_limit: timedelta, downtime_limit: timedelta
) -> datetime:
    """A backup's write grant must outlive the agent's work on the repository: delivery
    deadline, preflight probe, the first pass with the stack running, the downtime limit
    (restic is interrupted at the limit, plus 15 s) and a margin (stage 6 design, "Central
    contract", data grant)."""
    return delivery_deadline + PREFLIGHT + hot_limit + downtime_limit + MARGIN


@asynccontextmanager
async def granting(repository_id: UUID) -> AsyncIterator[None]:
    """Hold while creating and committing a grant; :class:`StorageError`
    (``repository_busy``) while the central maintains the repository."""
    try:
        async with data_grants.granting(repository_id):
            yield
    except DestinationError as err:
        raise StorageError(str(err), code=err.code) from None


async def create(
    db: AsyncSession,
    *,
    operation: Operation,
    repository_id: UUID,
    expires_at: datetime,
    now: datetime,
) -> DataGrant:
    """A write grant for the backup's node on its stack's repository; :class:`StorageError`
    when stage 5 refuses it (``grant_mismatch``, ``repository_not_ready``,
    ``repository_busy``)."""
    repository = await db.get(Repository, repository_id)
    if repository is None:
        raise StorageError("the stack's repository no longer exists", code="repository_not_ready")
    try:
        return await data_grants.create(
            db,
            operation=operation,
            repository=repository,
            mode=GrantMode.WRITE,
            now=now,
            expires_at=expires_at,
        )
    except DestinationError as err:
        raise StorageError(str(err), code=err.code) from None


async def end(db: AsyncSession, operation_id: UUID, reason: GrantEndReason, now: datetime) -> int:
    """End the operation's active grants; returns how many."""
    return await data_grants.end_for_operation(db, operation_id, reason, now)


async def active_on_repository(db: AsyncSession, repository_id: UUID, now: datetime) -> list[UUID]:
    """Operations holding an active (not ended, not expired) grant on the repository, whatever
    their state."""
    rows = await db.scalars(
        select(DataGrant.operation_id).where(
            DataGrant.repository_id == repository_id,
            DataGrant.ended_at.is_(None),
            DataGrant.expires_at > now,
        )
    )
    return list(rows)
