"""Read-only tokens for scripts (docs/dev/phase3-sign-in-design.md).

A token is sent as ``Authorization: Bearer fwt_...`` and sees what an observer sees."""

import secrets
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.auth.sessions import hash_token
from ferryway_central.db.models import ApiToken, User

PREFIX = "fwt_"
TOKEN_BYTES = 32
TOUCH_EVERY = timedelta(minutes=1)


async def create(
    db: AsyncSession, user_id: UUID, *, name: str, expires_at: datetime | None, now: datetime
) -> tuple[ApiToken, str]:
    """New row (flushed) and the token, which is not kept anywhere."""
    token = PREFIX + secrets.token_urlsafe(TOKEN_BYTES)
    row = ApiToken(
        user_id=user_id,
        name=name,
        token_hash=hash_token(token),
        created_at=now,
        expires_at=expires_at,
    )
    db.add(row)
    await db.flush()
    return row, token


def bearer(header: str | None) -> str | None:
    """The token of an ``Authorization`` header, or None when it is not a bearer one."""
    scheme, _, value = (header or "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else None


async def find(db: AsyncSession, token: str, *, now: datetime) -> tuple[ApiToken, User] | None:
    """The valid token and the enabled user who created it, or None."""
    if not token.startswith(PREFIX):
        return None
    row = (
        await db.execute(
            select(ApiToken, User)
            .join(User, User.id == ApiToken.user_id)
            .where(ApiToken.token_hash == hash_token(token))
        )
    ).one_or_none()
    if row is None:
        return None
    found, user = row
    expired = found.expires_at is not None and now >= found.expires_at
    if found.revoked_at is not None or expired or user.disabled:
        return None
    return found, user


def touch_due(token: ApiToken, *, now: datetime) -> bool:
    return token.last_used_at is None or now - token.last_used_at >= TOUCH_EVERY


async def touch(db: AsyncSession, token_id: UUID, *, now: datetime) -> None:
    """Record ``now`` as the last use; the caller commits."""
    await db.execute(
        update(ApiToken).where(ApiToken.id == token_id).values(last_used_at=now),
        execution_options={"synchronize_session": False},
    )
