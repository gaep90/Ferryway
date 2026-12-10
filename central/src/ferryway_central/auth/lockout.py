"""Lockout after repeated failures.

:attr:`LoginState.MAX_FAILURES` consecutive failures (password, login code or step-up code)
lock the user for :attr:`LoginState.LOCK_DURATION`; a complete login resets the count.

Concurrency: every check-and-count runs on the row returned by :func:`hold`, which is locked
until the transaction ends (``SELECT ... FOR UPDATE`` on PostgreSQL; on SQLite every write
transaction is exclusive, see :mod:`ferryway_central.db.engine`). Parallel attempts for the
same user are therefore decided one after the other: none can read a stale count, and once the
lock is set every later attempt is refused, even one whose (slow) password check ran in
parallel.
"""

import logging
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts, audit, clock
from ferryway_central.db.models import LoginState, Outcome, User
from ferryway_central.ids import uuid7

log = logging.getLogger(__name__)


def _insert_if_missing(db: AsyncSession, user_id: UUID) -> Any:
    dialect = db.get_bind().dialect.name
    insert = postgresql.insert if dialect == "postgresql" else sqlite.insert
    return (
        insert(LoginState)
        .values(id=uuid7(), user_id=user_id, failed_count=0, created_at=clock.utcnow())
        .on_conflict_do_nothing(index_elements=[LoginState.user_id])
    )


async def hold(db: AsyncSession, user_id: UUID) -> LoginState:
    """The user's login state (created if missing), locked until the transaction ends."""
    await db.execute(_insert_if_missing(db, user_id))
    state = await db.scalar(
        select(LoginState)
        .where(LoginState.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert state is not None
    return state


async def probe(db: AsyncSession) -> None:
    """The lookup :func:`hold` does, for a user that does not exist (same work on the
    unknown-user path of the login)."""
    await db.scalar(select(LoginState).where(LoginState.user_id == uuid7()).with_for_update())


def is_locked(state: LoginState, *, now: datetime) -> bool:
    return state.locked_until is not None and now < state.locked_until


async def register_failure(
    db: AsyncSession, user: User, state: LoginState, *, now: datetime, ip: str | None
) -> bool:
    """Count a failure on ``state`` (from :func:`hold`); returns True if this failure locked
    the user (audited)."""
    state.failed_count += 1
    if state.failed_count < LoginState.MAX_FAILURES:
        await db.flush()
        return False
    state.failed_count = 0
    state.locked_until = now + LoginState.LOCK_DURATION
    await db.flush()
    await audit.record(
        db,
        action="auth.locked",
        outcome=Outcome.DENIED,
        actor=user.id,
        actor_name=user.username,
        target=f"user:{user.id}",
        ip=ip,
        detail={"minutes": int(LoginState.LOCK_DURATION.total_seconds() // 60)},
    )
    log.warning("user %s locked after %d failures", user.id, LoginState.MAX_FAILURES)
    await alerts.failed_logins(db, user, LoginState.MAX_FAILURES)
    return True


async def reset(db: AsyncSession, state: LoginState) -> None:
    """Clear failures and any lock (after a complete login); closes the "repeated failed
    sign-ins" alert of the user."""
    state.failed_count = 0
    state.locked_until = None
    await db.flush()
    await alerts.signed_in(db, state.user_id)
