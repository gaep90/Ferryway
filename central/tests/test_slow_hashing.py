"""Argon2 work never runs while a transaction is open: with a slow hasher, a parallel write
(on SQLite: the database write lock) is not kept waiting by a login."""

import asyncio
import contextlib
import time
from collections.abc import Iterator
from typing import Any
from uuid import UUID

from argon2 import PasswordHasher
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock, settings_store
from ferryway_central.auth import accounts, flow, mfa
from ferryway_central.db.models import MfaPurpose, Role
from ferryway_central.security import passwords, totp

Factory = async_sessionmaker[AsyncSession]
PASSWORD = "test-only-password-1"  # noqa: S105 - fake test value
KEY = bytes(range(32))  # fake test key
DELAY = 0.1
# A write started 3 * DELAY into a login that held the database during its ten hashes would
# wait at least 7 * DELAY; one that is not held waits for the database only. The bound leaves
# room for a loaded machine (a 0.3002 s write was seen with a load average of 9 on 6 CPUs).
WRITE_BOUND = 5 * DELAY


class SlowHasher(PasswordHasher):
    """Cheap parameters plus a fixed delay per operation (10 operations: about 1 s)."""

    def hash(self, password: str | bytes, *, salt: bytes | None = None) -> str:
        time.sleep(DELAY)
        return super().hash(password, salt=salt)

    def verify(self, hash: str | bytes, password: str | bytes) -> bool:
        time.sleep(DELAY)
        return super().verify(hash, password)


@contextlib.contextmanager
def slow_hashing() -> Iterator[None]:
    previous = passwords.set_hasher(SlowHasher(time_cost=1, memory_cost=8, parallelism=1))
    try:
        yield
    finally:
        passwords.set_hasher(previous)


async def _prepare(factory: Factory, purpose: MfaPurpose) -> tuple[UUID, str]:
    """A user with a pending challenge; returns the challenge id and the TOTP secret."""
    async with factory() as db:
        user = await accounts.create_user(
            db, username="slow-example", password=PASSWORD, role=Role.ADMIN
        )
        secret = await mfa.start_enrolment(db, user, KEY)
        if purpose is MfaPurpose.LOGIN:
            cred = await mfa.get_totp(db, user.id)
            assert cred is not None
            cred.confirmed_at = clock.utcnow()
            await mfa.store_recovery_codes(db, user.id, await mfa.hash_recovery_codes())
        challenge = await mfa.new_challenge(db, user.id, purpose, now=clock.utcnow())
        await db.commit()
        return challenge.id, secret


async def _write_meanwhile(factory: Factory) -> float:
    """Seconds a write transaction started during the login takes."""
    await asyncio.sleep(3 * DELAY)
    started = time.monotonic()
    async with factory() as db:
        await settings_store.set_value(db, settings_store.AUDIT_RETENTION_DAYS, 100)
        await db.commit()
    return time.monotonic() - started


async def _attempt(factory: Factory, challenge_id: UUID, code: str) -> Any:
    async with factory() as db:
        try:
            return await flow.complete_mfa(db, KEY, challenge_id, code, ip=None, user_agent=None)
        except flow.AuthError as err:
            return err


async def test_wrong_recovery_code_does_not_hold_the_database(session_factory: Factory) -> None:
    challenge_id, _secret = await _prepare(session_factory, MfaPurpose.LOGIN)
    wrong = totp.new_recovery_codes()[0]  # well formed, not one of the user's codes
    started = time.monotonic()
    with slow_hashing():
        result, waited = await asyncio.gather(
            _attempt(session_factory, challenge_id, wrong), _write_meanwhile(session_factory)
        )
    assert time.monotonic() - started >= 10 * DELAY  # all ten codes were checked
    assert isinstance(result, flow.AuthError) and result.code == "code_rejected"
    assert waited < WRITE_BOUND


async def test_enrolment_does_not_hold_the_database(session_factory: Factory) -> None:
    challenge_id, secret = await _prepare(session_factory, MfaPurpose.ENROL)
    code = totp.code_at(secret, clock.utcnow())
    with slow_hashing():
        result, waited = await asyncio.gather(
            _attempt(session_factory, challenge_id, code), _write_meanwhile(session_factory)
        )
    assert isinstance(result, flow.LoginCompleted)
    assert result.recovery_codes is not None and len(result.recovery_codes) == 10
    assert waited < WRITE_BOUND
    # The codes stored are the ones shown.
    async with session_factory() as db:
        candidates = await mfa.unused_recovery_codes(db, result.user.id)
    assert await mfa.match_recovery_code(candidates, result.recovery_codes[3]) is not None
