"""Argon2 work never runs while a transaction is open: a parallel write (on SQLite: the database
write lock) begins and ends between two hashes of the same login. Checked by the order, never by
seconds: on a loaded machine (load average 7 on 6 CPUs) the write alone took up to 0.67 s, all of
it CPU time and waits for a CPU, none at the write lock."""

import asyncio
import contextlib
import threading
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
WAIT = 10.0  # only a failing test waits this long (SQLite's write lock gives up after 5 s)


class PausingHasher(PasswordHasher):
    """Cheap parameters; the fourth operation waits until the parallel write has ended."""

    def __init__(self) -> None:
        super().__init__(time_cost=1, memory_cost=8, parallelism=1)
        self.operations = 0
        self.paused = threading.Event()
        self.written = threading.Event()

    def _step(self) -> None:
        self.operations += 1
        if self.operations == 4:
            self.paused.set()
            self.written.wait(WAIT)

    def hash(self, password: str | bytes, *, salt: bytes | None = None) -> str:
        self._step()
        return super().hash(password, salt=salt)

    def verify(self, hash: str | bytes, password: str | bytes) -> bool:
        self._step()
        return super().verify(hash, password)


@contextlib.contextmanager
def pausing_hasher() -> Iterator[PausingHasher]:
    hasher = PausingHasher()
    previous = passwords.set_hasher(hasher)
    try:
        yield hasher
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


async def _write_meanwhile(factory: Factory, hasher: PausingHasher) -> int:
    """A write transaction while the login is in the middle of its hashes; returns how many it
    had begun when the write was committed."""
    try:
        assert await asyncio.to_thread(hasher.paused.wait, WAIT), "the login did not hash"
        async with factory() as db:
            await settings_store.set_value(db, settings_store.AUDIT_RETENTION_DAYS, 100)
            await db.commit()
        return hasher.operations
    finally:
        hasher.written.set()


async def _attempt(factory: Factory, challenge_id: UUID, code: str) -> Any:
    async with factory() as db:
        try:
            return await flow.complete_mfa(db, KEY, challenge_id, code, ip=None, user_agent=None)
        except flow.AuthError as err:
            return err


async def test_wrong_recovery_code_does_not_hold_the_database(session_factory: Factory) -> None:
    challenge_id, _secret = await _prepare(session_factory, MfaPurpose.LOGIN)
    wrong = totp.new_recovery_codes()[0]  # well formed, not one of the user's codes
    with pausing_hasher() as hasher:
        result, begun = await asyncio.gather(
            _attempt(session_factory, challenge_id, wrong),
            _write_meanwhile(session_factory, hasher),
        )
    assert hasher.operations == 10  # all ten codes were checked
    assert isinstance(result, flow.AuthError) and result.code == "code_rejected"
    assert begun == 4


async def test_enrolment_does_not_hold_the_database(session_factory: Factory) -> None:
    challenge_id, secret = await _prepare(session_factory, MfaPurpose.ENROL)
    code = totp.code_at(secret, clock.utcnow())
    with pausing_hasher() as hasher:
        result, begun = await asyncio.gather(
            _attempt(session_factory, challenge_id, code),
            _write_meanwhile(session_factory, hasher),
        )
    assert isinstance(result, flow.LoginCompleted)
    assert result.recovery_codes is not None and len(result.recovery_codes) == 10
    assert hasher.operations == 10
    assert begun == 4
    # The codes stored are the ones shown.
    async with session_factory() as db:
        candidates = await mfa.unused_recovery_codes(db, result.user.id)
    assert await mfa.match_recovery_code(candidates, result.recovery_codes[3]) is not None
