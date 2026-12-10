"""Parallel requests on separate sessions (SQLite and, with ./dev py-test-pg, PostgreSQL)."""

import asyncio
import contextlib

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock
from ferryway_central.auth import accounts, lockout
from ferryway_central.auth.accounts import AccountError
from ferryway_central.db.models import AuditEntry, LoginState, Role, User

PASSWORD = "test-only-password-1"  # noqa: S105 - fake test value

Factory = async_sessionmaker[AsyncSession]


async def _user(factory: Factory, username: str, role: Role = Role.OBSERVER) -> User:
    async with factory() as db:
        user = await accounts.create_user(db, username=username, password=PASSWORD, role=role)
        await db.commit()
        return user


async def test_parallel_failures_never_exceed_the_lockout(session_factory: Factory) -> None:
    user = await _user(session_factory, "user-example")
    now = clock.utcnow()

    async def attempt() -> str:
        async with session_factory() as db:
            state = await lockout.hold(db, user.id)
            if lockout.is_locked(state, now=now):
                await db.commit()
                return "refused"
            await asyncio.sleep(0.01)  # a slow check (password hashing) between read and write
            locked = await lockout.register_failure(db, user, state, now=now, ip=None)
            await db.commit()
            return "locked" if locked else "counted"

    results = await asyncio.gather(*(attempt() for _ in range(8)))
    assert sorted(results) == ["counted"] * 4 + ["locked"] + ["refused"] * 3
    async with session_factory() as db:
        state = await db.scalar(select(LoginState).where(LoginState.user_id == user.id))
        assert state is not None and state.locked_until is not None
        locks = await db.scalar(
            select(func.count()).select_from(AuditEntry).where(AuditEntry.action == "auth.locked")
        )
        assert locks == 1


async def test_parallel_demotions_keep_one_admin(session_factory: Factory) -> None:
    first = await _user(session_factory, "admin-one", Role.ADMIN)
    second = await _user(session_factory, "admin-two", Role.ADMIN)

    both_checked = asyncio.Barrier(2)

    async def demote(user: User) -> str:
        async with session_factory() as db:
            try:
                await accounts.change_user(db, user.id, role=Role.OBSERVER)
            except AccountError as err:
                return str(err.status)
            # Without serialisation both requests get here before either commits. With it, the
            # other one waits in change_user and this wait times out.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(both_checked.wait(), 0.5)
            await db.commit()
            return "ok"

    results = await asyncio.gather(demote(first), demote(second))
    assert sorted(results) == ["409", "ok"]
    async with session_factory() as db:
        assert await accounts.active_admins(db) == 1


async def test_parallel_creates_of_one_username(session_factory: Factory) -> None:
    async def create(name: str) -> str:
        async with session_factory() as db:
            try:
                await accounts.create_user(db, username=name, password=PASSWORD, role=Role.OBSERVER)
            except AccountError as err:
                return str(err.status)
            await asyncio.sleep(0.01)
            await db.commit()
            return "ok"

    results = await asyncio.gather(create("same-example"), create("SAME-example"))
    assert sorted(results) == ["409", "ok"]


@pytest.mark.parametrize("parallel", [2])
async def test_parallel_holds_create_one_state(session_factory: Factory, parallel: int) -> None:
    user = await _user(session_factory, "user-example")

    async def first_failure() -> None:
        async with session_factory() as db:
            state = await lockout.hold(db, user.id)
            await lockout.register_failure(db, user, state, now=clock.utcnow(), ip=None)
            await db.commit()

    await asyncio.gather(*(first_failure() for _ in range(parallel)))
    async with session_factory() as db:
        rows = list(await db.scalars(select(LoginState).where(LoginState.user_id == user.id)))
        assert len(rows) == 1 and rows[0].failed_count == parallel
