"""User accounts: username rules, creation, last-admin protection."""

import re
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import clock
from ferryway_central.db.models import Language, PasswordCredential, Role, User
from ferryway_central.security import passwords

_USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")


_TAKEN = "this username is already taken"


class AccountError(ValueError):
    """Invalid account data; the message is safe to show. ``status`` is the HTTP status,
    ``code`` a stable machine code for clients and the audit log."""

    def __init__(self, message: str, status: int = 422, *, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def check_username(username: str) -> str:
    """The username if valid, else :class:`AccountError`."""
    if not _USERNAME_RE.match(username):
        raise AccountError(
            "the username must be 1 to 64 characters: letters, digits and . _ @ - "
            "(starting with a letter or digit)",
            code="username_invalid",
        )
    return username


def check_password(password: str) -> None:
    try:
        passwords.check_policy(password)
    except passwords.PasswordPolicyError as exc:
        raise AccountError(str(exc), code="password_policy") from None


async def new_password_hash(password: str) -> str:
    """Check the policy and hash ``password``. Slow: call it outside any transaction (see
    :mod:`ferryway_central.db.engine`)."""
    check_password(password)
    return await passwords.hash_async(password)


async def create_user(
    db: AsyncSession,
    *,
    username: str,
    password: str | None = None,
    password_hash: str | None = None,
    role: Role,
    language: Language = Language.EN,
    disabled: bool = False,
) -> User:
    """Create a user with a password (flushed). TOTP is enrolled at first login.

    Pass ``password_hash`` from :func:`new_password_hash`, computed before the transaction; a
    plain ``password`` is hashed here, inside the caller's transaction (tests, tools).
    A taken username (also when a concurrent request created it first) is an
    :class:`AccountError` with status 409."""
    check_username(username)
    if password_hash is None:
        if password is None:
            raise ValueError("password or password_hash is required")
        check_password(password)
        password_hash = await passwords.hash_async(password)
    user = await add_user(db, username=username, role=role, language=language, disabled=disabled)
    db.add(PasswordCredential(user_id=user.id, hash=password_hash, changed_at=clock.utcnow()))
    await db.flush()
    return user


async def add_user(
    db: AsyncSession,
    *,
    username: str,
    role: Role,
    language: Language = Language.EN,
    disabled: bool = False,
) -> User:
    """A user without a password (flushed): the caller gives them a way to sign in. Same errors
    as :func:`create_user`."""
    check_username(username)
    taken = await db.scalar(select(User.id).where(User.username_key == User.key_for(username)))
    if taken is not None:
        raise AccountError(_TAKEN, status=409, code="username_taken")
    user = User(
        username=username,
        role=role.value,
        language=language.value,
        disabled=disabled,
        created_at=clock.utcnow(),
    )
    try:
        async with db.begin_nested():
            db.add(user)
            await db.flush()
    except IntegrityError:
        raise AccountError(_TAKEN, status=409, code="username_taken") from None
    return user


async def with_password(db: AsyncSession) -> set[UUID]:
    """Users who can sign in with a password; the others only with their external account."""
    return set(await db.scalars(select(PasswordCredential.user_id)))


async def set_password_hash(db: AsyncSession, user_id: UUID, new_hash: str) -> None:
    """Store a hash from :func:`new_password_hash` as the user's password (flushed)."""
    cred = await db.scalar(select(PasswordCredential).where(PasswordCredential.user_id == user_id))
    if cred is None:
        db.add(PasswordCredential(user_id=user_id, hash=new_hash, changed_at=clock.utcnow()))
    else:
        cred.hash = new_hash
        cred.changed_at = clock.utcnow()
    await db.flush()


async def active_admins(db: AsyncSession) -> int:
    """Number of enabled admins."""
    count = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(User.role == Role.ADMIN.value, User.disabled.is_(False))
    )
    return int(count or 0)


async def change_user(
    db: AsyncSession, user_id: UUID, *, role: Role | None = None, disabled: bool | None = None
) -> tuple[User, dict[str, object]]:
    """Apply role / disabled changes (flushed); returns the user and what changed.

    Refuses (409) to leave no enabled admin. Changes are serialised: the enabled admins are
    locked first (``FOR UPDATE`` on PostgreSQL; SQLite write transactions are exclusive), so two
    concurrent requests demoting two different admins cannot both succeed. Raises
    :class:`AccountError` 404 for an unknown user.
    """
    await db.execute(
        select(User.id)
        .where(User.role == Role.ADMIN.value, User.disabled.is_(False))
        .with_for_update()
    )
    user = await db.get(User, user_id, populate_existing=True)
    if user is None:
        raise AccountError("user not found", status=404, code="not_found")
    changes: dict[str, object] = {}
    if role is not None and role.value != user.role:
        changes["role"] = role.value
    if disabled is not None and disabled != user.disabled:
        changes["disabled"] = disabled
    if not changes:
        return user, changes
    was_active_admin = user.role == Role.ADMIN.value and not user.disabled
    user.role = str(changes.get("role", user.role))
    user.disabled = bool(changes.get("disabled", user.disabled))
    await db.flush()
    if was_active_admin and await active_admins(db) == 0:
        raise AccountError("at least one enabled admin must remain", status=409, code="last_admin")
    return user, changes
