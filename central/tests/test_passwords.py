import pytest
from argon2 import PasswordHasher

from ferryway_central.security import passwords

PW = "test-only-password-1"


def test_policy() -> None:
    passwords.check_policy("x" * passwords.MIN_LENGTH)
    with pytest.raises(passwords.PasswordPolicyError, match="at least 12") as err:
        passwords.check_policy("short-pw")
    assert "short-pw" not in str(err.value)
    with pytest.raises(passwords.PasswordPolicyError, match="at most"):
        passwords.check_policy("x" * (passwords.MAX_LENGTH + 1))


def test_hash_and_verify() -> None:
    encoded = passwords.hash_secret(PW)
    assert encoded.startswith("$argon2id$")
    assert PW not in encoded
    assert passwords.verify_secret(encoded, PW)
    assert not passwords.verify_secret(encoded, PW + "x")
    assert not passwords.verify_secret("not-a-hash", PW)
    assert passwords.hash_secret(PW) != encoded  # random salt


def test_needs_rehash_and_dummy() -> None:
    encoded = passwords.hash_secret(PW)
    assert not passwords.needs_rehash(encoded)
    assert passwords.needs_rehash("garbage")
    previous = passwords.set_hasher(PasswordHasher(time_cost=2, memory_cost=8, parallelism=1))
    try:
        assert passwords.needs_rehash(encoded)
        passwords.dummy_verify(PW)  # no exception, uses the current parameters
    finally:
        passwords.set_hasher(previous)


def test_production_defaults_are_argon2id_rfc9106() -> None:
    hasher = PasswordHasher()
    assert hasher.type.name == "ID"
    assert hasher.memory_cost >= 64 * 1024


async def test_async_wrappers() -> None:
    encoded = await passwords.hash_async(PW)
    assert await passwords.verify_async(encoded, PW)
    assert not await passwords.verify_async(encoded, "wrong-password-1")
    await passwords.dummy_verify_async(PW)


async def test_busy_hasher_rejects_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "MAX_QUEUED", 0)
    with pytest.raises(passwords.HasherBusyError):
        await passwords.dummy_verify_async("test-only-password", reject_when_busy=True)
    with pytest.raises(passwords.HasherBusyError):
        await passwords.verify_async("x", "test-only-password", reject_when_busy=True)
    encoded = await passwords.hash_async("test-only-password")  # waits instead
    assert await passwords.verify_async(encoded, "test-only-password")
