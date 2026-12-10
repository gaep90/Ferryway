"""Password hashing with Argon2id (argon2-cffi, RFC 9106 low-memory defaults) and the policy.

Policy: at least :data:`MIN_LENGTH` characters, at most :data:`MAX_LENGTH` (hashing cost
bound). Hashing is CPU and memory heavy: async code uses :func:`hash_async` /
:func:`verify_async`, which run in a worker thread. :func:`dummy_verify` spends the same time as
a real verification, so a login for an unknown user is not faster than a wrong password.
Error messages never contain the password.

Each hash or verification needs about 64 MiB and a CPU for a while, so at most
:data:`MAX_RUNNING` run at once; the rest wait. Callers facing unauthenticated clients (the
login) pass ``reject_when_busy=True`` and get :class:`HasherBusyError` instead of waiting when
:data:`MAX_QUEUED` operations are already running or waiting.
"""

import asyncio
import functools
import os
import threading
from collections.abc import Callable

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_LENGTH = 12
MAX_LENGTH = 1024

_hasher = PasswordHasher()

MAX_RUNNING = max(1, min(4, os.cpu_count() or 1))
MAX_QUEUED = 32
_running = threading.BoundedSemaphore(MAX_RUNNING)
_queued = 0
_queued_lock = threading.Lock()


class HasherBusyError(Exception):
    """Too many password checks in progress; the message is safe to show."""

    status = 429
    code = "busy"

    def __init__(self) -> None:
        super().__init__("the central is busy checking other sign-ins; try again in a few seconds")


class PasswordPolicyError(ValueError):
    """The password does not satisfy the policy (message is safe to show)."""


def check_policy(password: str) -> None:
    """Raise :class:`PasswordPolicyError` unless ``password`` satisfies the policy."""
    if len(password) < MIN_LENGTH:
        raise PasswordPolicyError(f"the password must be at least {MIN_LENGTH} characters long")
    if len(password) > MAX_LENGTH:
        raise PasswordPolicyError(f"the password must be at most {MAX_LENGTH} characters long")


def set_hasher(hasher: PasswordHasher) -> PasswordHasher:
    """Replace the hasher (tests use cheap parameters); returns the previous one."""
    global _hasher
    previous, _hasher = _hasher, hasher
    _dummy_hash.cache_clear()
    return previous


def hash_secret(secret: str) -> str:
    """Argon2id encoded hash of ``secret`` (a password or a recovery code)."""
    return _hasher.hash(secret)


def verify_secret(encoded: str, secret: str) -> bool:
    """True if ``secret`` matches the encoded hash; False on mismatch or a malformed hash."""
    try:
        return _hasher.verify(encoded, secret)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(encoded: str) -> bool:
    """True if ``encoded`` was made with other parameters than the current hasher's."""
    try:
        return _hasher.check_needs_rehash(encoded)
    except InvalidHashError:
        return True


@functools.cache
def _dummy_hash() -> str:
    return _hasher.hash("ferryway-dummy-password")


def dummy_verify(secret: str) -> None:
    """Spend the time of one verification (unknown user, disabled user...)."""
    verify_secret(_dummy_hash(), secret)


def _limited[T](fn: Callable[..., T], *args: str) -> T:
    with _running:
        return fn(*args)


async def _run[T](fn: Callable[..., T], *args: str, reject_when_busy: bool = False) -> T:
    global _queued
    with _queued_lock:
        if reject_when_busy and _queued >= MAX_QUEUED:
            raise HasherBusyError
        _queued += 1
    try:
        return await asyncio.to_thread(_limited, fn, *args)
    finally:
        with _queued_lock:
            _queued -= 1


async def hash_async(secret: str) -> str:
    return await _run(hash_secret, secret)


async def verify_async(encoded: str, secret: str, *, reject_when_busy: bool = False) -> bool:
    return await _run(verify_secret, encoded, secret, reject_when_busy=reject_when_busy)


async def dummy_verify_async(secret: str, *, reject_when_busy: bool = False) -> None:
    await _run(dummy_verify, secret, reject_when_busy=reject_when_busy)
