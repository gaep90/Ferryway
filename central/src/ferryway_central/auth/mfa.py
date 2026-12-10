"""Second factor: TOTP credential, recovery codes and MFA challenges.

The TOTP secret is stored encrypted (column ``totp_credentials.secret``) with the key given by
the caller: the db-secrets key, or the setup key while the setup wizard has no master key yet.
Code checks and recovery code use are conditional updates, so two concurrent requests cannot
both accept the same code. Argon2 work on recovery codes (:func:`hash_recovery_codes`,
:func:`match_recovery_code`) is slow: callers run it outside any transaction.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import CursorResult, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import MfaChallenge, MfaPurpose, RecoveryCode, TotpCredential, User
from ferryway_central.security import crypto, passwords, totp


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)


# --- TOTP credential -------------------------------------------------------------------


async def get_totp(db: AsyncSession, user_id: UUID) -> TotpCredential | None:
    return await db.scalar(
        select(TotpCredential)
        .where(TotpCredential.user_id == user_id)
        .execution_options(populate_existing=True)
    )


async def is_enrolled(db: AsyncSession, user_id: UUID) -> bool:
    cred = await get_totp(db, user_id)
    return cred is not None and cred.confirmed_at is not None


async def start_enrolment(db: AsyncSession, user: User, key: bytes) -> str:
    """Replace any unconfirmed TOTP credential of ``user`` with a new secret; returns it.

    Raises ValueError if the user already has a confirmed credential.
    """
    cred = await get_totp(db, user.id)
    if cred is not None:
        if cred.confirmed_at is not None:
            raise ValueError("TOTP already enrolled")
        await db.delete(cred)
        await db.flush()
    secret = totp.new_secret()
    cred = TotpCredential(user_id=user.id)
    crypto.seal(key, cred, "secret", secret.encode("ascii"))
    db.add(cred)
    await db.flush()
    return secret


def read_secret(cred: TotpCredential, key: bytes) -> str:
    return crypto.unseal(key, cred, "secret").decode("ascii")


def reseal(cred: TotpCredential, old_key: bytes, new_key: bytes) -> None:
    """Re-encrypt the secret under ``new_key``."""
    crypto.seal(new_key, cred, "secret", crypto.unseal(old_key, cred, "secret"))


def match_code(cred: TotpCredential, key: bytes, code: str, *, now: datetime) -> int | None:
    """The time step ``code`` belongs to if it is valid now and newer than the last accepted
    step; None otherwise. Does not spend the code: see :func:`spend_step`."""
    return totp.match_step(read_secret(cred, key), code, now, cred.last_used_step)


async def check_code(
    db: AsyncSession, cred: TotpCredential, key: bytes, code: str, *, now: datetime
) -> bool:
    """Accept ``code`` once: it must be valid now and newer than the last accepted step."""
    step = match_code(cred, key, code, now=now)
    return step is not None and await spend_step(db, cred, step)


async def spend_step(db: AsyncSession, cred: TotpCredential, step: int) -> bool:
    """Record ``step`` as used (conditional update); False if it, or a later step, already was."""
    result = await db.execute(
        update(TotpCredential)
        .where(
            TotpCredential.id == cred.id,
            or_(TotpCredential.last_used_step.is_(None), TotpCredential.last_used_step < step),
        )
        .values(last_used_step=step)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(result) != 1:
        return False
    cred.last_used_step = step
    return True


async def reset_mfa(db: AsyncSession, user_id: UUID) -> None:
    """Remove TOTP credential, recovery codes and pending challenges: the user enrols again."""
    await db.execute(delete(TotpCredential).where(TotpCredential.user_id == user_id))
    await db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    await db.execute(delete(MfaChallenge).where(MfaChallenge.user_id == user_id))


# --- recovery codes --------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class NewRecoveryCodes:
    """Recovery codes (to show once) and their hashes (to store)."""

    codes: list[str]
    hashes: list[str]


async def hash_recovery_codes() -> NewRecoveryCodes:
    """New recovery codes and their Argon2 hashes (slow: outside any transaction)."""
    codes = totp.new_recovery_codes()
    hashes = []
    for code in codes:
        normalized = totp.normalize_recovery_code(code)
        assert normalized is not None
        hashes.append(await passwords.hash_async(normalized))
    return NewRecoveryCodes(codes, hashes)


async def store_recovery_codes(db: AsyncSession, user_id: UUID, new: NewRecoveryCodes) -> None:
    """Replace the user's recovery codes with ``new`` (flushed)."""
    await db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    for code_hash in new.hashes:
        db.add(RecoveryCode(user_id=user_id, code_hash=code_hash))
    await db.flush()


async def unused_recovery_codes(db: AsyncSession, user_id: UUID) -> list[tuple[UUID, str]]:
    """Ids and hashes of the user's unused recovery codes."""
    rows = await db.execute(
        select(RecoveryCode.id, RecoveryCode.code_hash).where(
            RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None)
        )
    )
    return [(row.id, row.code_hash) for row in rows]


async def match_recovery_code(
    candidates: list[tuple[UUID, str]], code: str, *, reject_when_busy: bool = False
) -> UUID | None:
    """Id of the candidate ``code`` matches, or None (slow: outside any transaction)."""
    normalized = totp.normalize_recovery_code(code)
    if normalized is None:
        return None
    for code_id, code_hash in candidates:
        if await passwords.verify_async(code_hash, normalized, reject_when_busy=reject_when_busy):
            return code_id
    return None


async def spend_recovery_code(db: AsyncSession, code_id: UUID, *, now: datetime) -> bool:
    """Mark the recovery code as used (conditional update); False if it already was."""
    result = await db.execute(
        update(RecoveryCode)
        .where(RecoveryCode.id == code_id, RecoveryCode.used_at.is_(None))
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    return _rowcount(result) == 1


async def recovery_codes_left(db: AsyncSession, user_id: UUID) -> int:
    rows = await db.scalars(
        select(RecoveryCode.id).where(
            RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None)
        )
    )
    return len(list(rows))


# --- challenges ------------------------------------------------------------------------


async def new_challenge(
    db: AsyncSession, user_id: UUID, purpose: MfaPurpose, *, now: datetime
) -> MfaChallenge:
    """New challenge for ``user_id``; previous challenges of the user are dropped."""
    await db.execute(delete(MfaChallenge).where(MfaChallenge.user_id == user_id))
    challenge = MfaChallenge(
        user_id=user_id,
        purpose=purpose.value,
        created_at=now,
        expires_at=now + MfaChallenge.TTL,
        attempts=0,
    )
    db.add(challenge)
    await db.flush()
    return challenge


async def take_attempt(
    db: AsyncSession, challenge_id: UUID, *, now: datetime
) -> MfaChallenge | None:
    """Count one attempt on a live challenge; None if missing, expired or exhausted."""
    result = await db.execute(
        update(MfaChallenge)
        .where(
            MfaChallenge.id == challenge_id,
            MfaChallenge.expires_at > now,
            MfaChallenge.attempts < MfaChallenge.MAX_ATTEMPTS,
        )
        .values(attempts=MfaChallenge.attempts + 1)
        .execution_options(synchronize_session=False)
    )
    if _rowcount(result) != 1:
        return None
    challenge = await db.get(MfaChallenge, challenge_id, populate_existing=True)
    return challenge


async def drop_challenge(db: AsyncSession, challenge_id: UUID) -> None:
    await db.execute(delete(MfaChallenge).where(MfaChallenge.id == challenge_id))
