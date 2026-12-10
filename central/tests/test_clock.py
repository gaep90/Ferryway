from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, clock
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Role, User

FIXED = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_source_reaches_names_imported_before() -> None:
    previous = clock.set_source(lambda: FIXED)
    try:
        assert utcnow() == clock.utcnow() == FIXED
    finally:
        clock.set_source(previous)
    assert utcnow() != FIXED and utcnow().tzinfo is UTC


async def test_audit_and_model_defaults_follow_the_source(session: AsyncSession) -> None:
    previous = clock.set_source(lambda: FIXED)
    try:
        entry = await audit.record(session, action="test.clock")
        user = User(username="clock-example", role=Role.OBSERVER.value, language="en")
        session.add(user)
        await session.flush()
    finally:
        clock.set_source(previous)
    assert entry.at == FIXED and user.created_at == FIXED
