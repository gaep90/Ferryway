import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import audit, settings_store
from ferryway_central.db.models import AuditEntry, MfaChallenge, Role, User, UserSession
from ferryway_central.maintenance import purge_expired

NOW = datetime(2030, 6, 1, tzinfo=UTC)


async def _count(s: AsyncSession, model: type) -> int:
    return int(await s.scalar(select(func.count()).select_from(model)) or 0)


async def test_purge_expired(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        user = User(username="purge-example", role=Role.ADMIN)
        s.add(user)
        await s.flush()

        def sess(created: timedelta, used: timedelta, revoked: timedelta | None = None) -> None:
            s.add(
                UserSession(
                    user_id=user.id,
                    token_hash=uuid.uuid4().hex * 2,
                    created_at=NOW - created,
                    last_used_at=NOW - used,
                    revoked_at=None if revoked is None else NOW - revoked,
                )
            )

        sess(timedelta(minutes=10), timedelta(minutes=1))  # active: kept
        sess(timedelta(hours=2), timedelta(hours=1))  # idle-expired < 1 day ago: kept
        sess(timedelta(days=2), timedelta(days=2))  # idle-expired > 1 day ago: purged
        sess(timedelta(hours=40), timedelta(minutes=5))  # absolute 12 h + 1 day passed: purged
        sess(timedelta(hours=3), timedelta(hours=3), revoked=timedelta(hours=25))  # purged
        for age in (timedelta(hours=1), timedelta(days=2)):
            s.add(MfaChallenge(user_id=user.id, purpose="login", expires_at=NOW - age, attempts=0))
        await audit.record(s, action="old.example", at=NOW - timedelta(days=366))
        await audit.record(s, action="recent.example", at=NOW - timedelta(days=364))

    result = await purge_expired(session_factory, now=NOW)
    assert (result.audit_entries, result.sessions, result.mfa_challenges) == (1, 3, 1)
    async with session_factory() as s:
        assert await _count(s, UserSession) == 2
        assert await _count(s, MfaChallenge) == 1
        actions = list(await s.scalars(select(AuditEntry.action).order_by(AuditEntry.action)))
        assert actions == ["maintenance.purge", "recent.example"]
        purge = await s.scalar(select(AuditEntry).where(AuditEntry.action == "maintenance.purge"))
        assert purge is not None and purge.actor == audit.SYSTEM
        assert purge.detail == {
            "audit_entries": 1,
            "sessions": 3,
            "mfa_challenges": 1,
            "audit_retention_days": 365,
        }
    # Nothing left to delete: no new entry.
    result = await purge_expired(session_factory, now=NOW)
    assert (result.audit_entries, result.sessions, result.mfa_challenges) == (0, 0, 0)
    async with session_factory() as s:
        assert await _count(s, AuditEntry) == 2


async def test_retention_settings_apply(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        await settings_store.set_value(s, settings_store.AUDIT_RETENTION_DAYS, 30)
        await audit.record(s, action="a.example", at=NOW - timedelta(days=31))
        await audit.record(s, action="b.example", at=NOW - timedelta(days=29))
    result = await purge_expired(session_factory, now=NOW)
    assert result.audit_entries == 1
