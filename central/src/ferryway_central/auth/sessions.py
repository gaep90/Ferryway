"""Server-side web sessions.

The browser holds an opaque random token in the ``ferryway_session`` cookie (``HttpOnly``,
``SameSite=Strict``, ``Secure`` unless disabled, ``Path=/``); the database stores only its
SHA-256. A session ends after :attr:`UserSession.IDLE_TIMEOUT` without requests, after
:attr:`UserSession.ABSOLUTE_TIMEOUT` in any case, on logout, or when revoked. The time of the
last request is written at most once per :data:`TOUCH_EVERY`, not at every request: each write
is a transaction with an fsync that other writers wait for. The idle timeout can therefore end
a session up to that much early, never late.
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from ferryway_central.db.models import User, UserSession

COOKIE_NAME = "ferryway_session"
TOKEN_BYTES = 32
TOUCH_EVERY = timedelta(minutes=1)


def hash_token(token: str) -> str:
    """SHA-256 (hex) of a session token, as stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_session(
    db: AsyncSession,
    user_id: UUID,
    *,
    now: datetime,
    ip: str | None,
    user_agent: str | None,
) -> tuple[UserSession, str]:
    """New session row (flushed) and the token to put in the cookie."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    row = UserSession(
        user_id=user_id,
        token_hash=hash_token(token),
        created_at=now,
        last_used_at=now,
        ip=ip[:64] if ip else None,
        user_agent=user_agent[:512] if user_agent else None,
    )
    db.add(row)
    await db.flush()
    return row, token


async def find_session(
    db: AsyncSession, token: str, *, now: datetime
) -> tuple[UserSession, User] | None:
    """The valid session for ``token`` and its (enabled) user, or None."""
    row = (
        await db.execute(
            select(UserSession, User)
            .join(User, User.id == UserSession.user_id)
            .where(UserSession.token_hash == hash_token(token))
        )
    ).one_or_none()
    if row is None:
        return None
    session, user = row
    if session.revoked_at is not None or now >= session.expires_at() or user.disabled:
        return None
    return session, user


def touch_due(session: UserSession, *, now: datetime) -> bool:
    return now - session.last_used_at >= TOUCH_EVERY


async def touch(db: AsyncSession, session: UserSession, *, now: datetime) -> None:
    """Record ``now`` as the last use of ``session`` (which may belong to another database
    session); the caller commits."""
    await db.execute(
        update(UserSession).where(UserSession.id == session.id).values(last_used_at=now),
        execution_options={"synchronize_session": False},
    )
    set_committed_value(session, "last_used_at", now)


async def revoke_all(
    db: AsyncSession, user_id: UUID, *, now: datetime, keep: UUID | None = None
) -> None:
    """Revoke every open session of ``user_id`` except ``keep``."""
    stmt = update(UserSession).where(
        UserSession.user_id == user_id, UserSession.revoked_at.is_(None)
    )
    if keep is not None:
        stmt = stmt.where(UserSession.id != keep)
    await db.execute(stmt.values(revoked_at=now))


def set_cookie(response: Response, token: str, *, secure: bool) -> None:
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="strict", secure=secure, path="/"
    )


def clear_cookie(response: Response, *, secure: bool) -> None:
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="strict", secure=secure, path="/")
