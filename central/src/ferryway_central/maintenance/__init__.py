"""Periodic maintenance: table expiry (``purge_expired``), run at startup and hourly. A purge
that deletes rows writes an audit entry (actor ``system``, action ``maintenance.purge``) with
the counts. Finished fast reads (``inventory``, ``definition.read`` operations) older than
:data:`OPERATIONS_RETENTION` are deleted too, without an audit entry (they are not history;
later operation types are kept)."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import CursorResult, delete, or_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import audit, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models import MfaChallenge, Operation, OperationStatus, UserSession

log = logging.getLogger(__name__)

PURGE_EVERY = timedelta(hours=1)
OPERATIONS_RETENTION = timedelta(days=30)
PURGED_OPERATION_TYPES = ("inventory", "definition.read")


@dataclass(frozen=True)
class PurgeResult:
    audit_entries: int
    sessions: int
    mfa_challenges: int


def _count(result: object) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)


async def purge_expired_in(session: AsyncSession, now: datetime | None = None) -> PurgeResult:
    """Delete expired rows using the retention settings (caller commits)."""
    now = now or utcnow()
    audit_days = await settings_store.get(session, settings_store.AUDIT_RETENTION_DAYS)
    grace_days = await settings_store.get(session, settings_store.AUTH_EXPIRED_RETENTION_DAYS)
    grace = timedelta(days=grace_days)
    audit_count = await audit.purge_older_than(session, now - timedelta(days=audit_days))
    sessions = await session.execute(
        delete(UserSession).where(
            or_(
                UserSession.revoked_at < now - grace,
                UserSession.last_used_at < now - UserSession.IDLE_TIMEOUT - grace,
                UserSession.created_at < now - UserSession.ABSOLUTE_TIMEOUT - grace,
            )
        )
    )
    challenges = await session.execute(
        delete(MfaChallenge).where(MfaChallenge.expires_at < now - grace)
    )
    operations = await session.execute(
        delete(Operation).where(
            Operation.type.in_(PURGED_OPERATION_TYPES),
            Operation.status.not_in([s.value for s in OperationStatus.open()]),
            Operation.created_at < now - OPERATIONS_RETENTION,
        )
    )
    if _count(operations):
        log.info("purged %d finished fast-read operations", _count(operations))
    result = PurgeResult(audit_count, _count(sessions), _count(challenges))
    if any((result.audit_entries, result.sessions, result.mfa_challenges)):
        await audit.record(
            session,
            action="maintenance.purge",
            at=now,
            detail={
                "audit_entries": result.audit_entries,
                "sessions": result.sessions,
                "mfa_challenges": result.mfa_challenges,
                "audit_retention_days": audit_days,
            },
        )
    return result


async def purge_expired(
    session_factory: async_sessionmaker[AsyncSession], now: datetime | None = None
) -> PurgeResult:
    """Purge expired audit entries, sessions and MFA challenges in one transaction."""
    async with session_factory.begin() as session:
        result = await purge_expired_in(session, now)
    if any((result.audit_entries, result.sessions, result.mfa_challenges)):
        log.info(
            "purged %d audit entries, %d sessions, %d MFA challenges",
            result.audit_entries,
            result.sessions,
            result.mfa_challenges,
        )
    return result


async def purge_loop(
    session_factory: async_sessionmaker[AsyncSession], every: timedelta = PURGE_EVERY
) -> None:
    """Run :func:`purge_expired` every ``every`` (as a task); errors are logged and retried."""
    while True:
        await asyncio.sleep(every.total_seconds())
        try:
            await purge_expired(session_factory)
        except Exception:
            log.exception("purge of expired rows failed")


async def overview_counts(session: AsyncSession, now: datetime | None = None) -> dict[str, int]:
    """Stage 9 maintenance counts for the stage 12 Overview
    (:func:`ferryway_central.maintenance.overview.overview_counts`)."""
    from ferryway_central.maintenance.overview import overview_counts as counts

    return await counts(session, now)
