"""Data grants of a running operation (stage 5 "Permission endpoint and data grants").

STAGE 5 STAND-IN: stage 5 owns the grant table and the permission endpoint. These functions
follow its described interface over the stand-in model
(:mod:`ferryway_central.db.models_grants`); after the merge the integrator points them at
stage 5's own functions (same columns, same semantics) and deletes the stand-in. Every
function works inside the caller's transaction.
"""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models_grants import DataGrant, GrantEndReason, GrantMode

PREFLIGHT = timedelta(minutes=2)
MARGIN = timedelta(minutes=10)


def backup_expiry(delivery_deadline: datetime, downtime_limit: timedelta) -> datetime:
    """A backup's write grant must outlive the agent's work on the repository: delivery
    deadline, preflight probe, the downtime limit (restic is interrupted at the limit, plus
    15 s) and a margin (stage 6 design, "Central contract", data grant)."""
    return delivery_deadline + PREFLIGHT + downtime_limit + MARGIN


async def create(
    db: AsyncSession,
    *,
    operation_id: UUID,
    node_id: UUID,
    repository_id: UUID,
    mode: GrantMode,
    expires_at: datetime,
) -> DataGrant:
    grant = DataGrant(
        operation_id=operation_id,
        node_id=node_id,
        repository_id=repository_id,
        mode=mode.value,
        expires_at=expires_at,
    )
    db.add(grant)
    await db.flush()
    return grant


async def end(db: AsyncSession, operation_id: UUID, reason: GrantEndReason, now: datetime) -> int:
    """End the operation's active grants; returns how many."""
    result = await db.execute(
        update(DataGrant)
        .where(DataGrant.operation_id == operation_id, DataGrant.ended_at.is_(None))
        .values(ended_at=now, end_reason=reason.value)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def active_on_repository(db: AsyncSession, repository_id: UUID, now: datetime) -> list[UUID]:
    """Operations holding an active (not ended, not expired) grant on the repository."""
    rows = await db.scalars(
        select(DataGrant.operation_id).where(
            DataGrant.repository_id == repository_id,
            DataGrant.ended_at.is_(None),
            DataGrant.expires_at > now,
        )
    )
    return list(rows)
