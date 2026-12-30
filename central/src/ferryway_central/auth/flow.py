"""Login: password, then a code (TOTP or recovery code), or TOTP enrolment at first login.

1. :func:`start_login` checks username and password and opens an MFA challenge. Its purpose is
   ``enrol`` when the user has no confirmed TOTP: a new secret is generated and returned as an
   ``otpauth`` URI. Unknown user, disabled user, wrong password and locked account get the same
   message and take the same time (a dummy hash verification).
2. :func:`complete_mfa` checks the code against the challenge (5 attempts, 5 minutes). On
   success it opens a session; an enrolment also returns 10 recovery codes, shown once.
   Argon2 work (password, recovery codes) never runs inside a transaction.

Both functions commit their changes, including failure counts and audit entries, and raise
:class:`AuthError` with a message that is safe to show.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, clock
from ferryway_central.auth import lockout, mfa, sessions
from ferryway_central.db.models import (
    LoginState,
    MfaChallenge,
    MfaPurpose,
    Outcome,
    PasswordCredential,
    User,
)
from ferryway_central.ids import uuid7
from ferryway_central.security import passwords, totp

log = logging.getLogger(__name__)

LOGIN_FAILED = (
    "login failed: wrong username or password, or the account is locked for 5 minutes "
    "after 5 failed attempts"
)
CODE_FAILED = "wrong or already used code; enter the current code from your authenticator app"
CHALLENGE_GONE = "the login attempt expired or had too many wrong codes; log in again"
LOCKED = "too many failed attempts: the account is locked for 5 minutes; log in again later"


class AuthError(Exception):
    """Authentication refused. ``str(error)`` is safe to show to the user.

    Status: 401 wrong credentials or code (the same login can go on), 410 the MFA challenge is
    gone (expired, too many codes: log in again), 423 the account got locked during the code
    step (log in again later), 429 too many failures (see :mod:`ferryway_central.api.auth`).
    ``code`` is a stable machine code. A wrong password and a locked account share
    ``login_failed`` at the password step, so a client cannot tell which usernames exist.
    """

    def __init__(self, message: str, status: int = 401, *, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True, repr=False)
class LoginStarted:
    challenge_id: UUID
    purpose: MfaPurpose
    otpauth: str | None = None


@dataclass(frozen=True, repr=False)
class LoginCompleted:
    user: User
    token: str
    recovery_codes: list[str] | None = field(default=None)


async def password_hash(db: AsyncSession, user_id: UUID) -> str | None:
    return await db.scalar(
        select(PasswordCredential.hash).where(PasswordCredential.user_id == user_id)
    )


async def start_login(
    db: AsyncSession, key: bytes, username: str, password: str, *, ip: str | None
) -> LoginStarted:
    """Step 1 (see module docstring).

    The password check runs outside any transaction (it is slow); the decision is taken after
    it, on the user's locked login state (:func:`lockout.hold`), so parallel guesses cannot get
    past the lockout. Raises :class:`passwords.HasherBusyError` when too many checks run.
    """
    user = await db.scalar(select(User).where(User.username_key == User.key_for(username)))
    # Same query whether the user exists or not.
    stored = await password_hash(db, user.id if user is not None else uuid7())
    await db.commit()  # end the read transaction before the slow check
    if user is None or stored is None:
        await passwords.dummy_verify_async(password, reject_when_busy=True)
        ok = False
    else:
        ok = await passwords.verify_async(stored, password, reject_when_busy=True)
    new_hash = (
        await passwords.hash_async(password)
        if ok and stored and passwords.needs_rehash(stored)
        else None
    )

    now = clock.utcnow()
    if user is None or stored is None:
        await lockout.probe(db)
        await audit.record(
            db, action="auth.login", outcome=Outcome.FAILURE, ip=ip, detail={"reason": "unknown"}
        )
        await db.commit()
        raise AuthError(LOGIN_FAILED, code="login_failed")
    state = await lockout.hold(db, user.id)
    await db.refresh(user)
    reason = None
    if user.disabled:
        reason = "disabled"
    elif lockout.is_locked(state, now=now):
        reason = "locked"
    elif not ok:
        reason = "password"
        await lockout.register_failure(db, user, state, now=now, ip=ip)
    if reason is not None:
        await audit.record(
            db,
            action="auth.login",
            outcome=Outcome.FAILURE,
            actor=user.id,
            actor_name=user.username,
            ip=ip,
            detail={"reason": reason},
        )
        await db.commit()
        raise AuthError(LOGIN_FAILED, code="login_failed")

    if new_hash is not None:
        cred = await db.scalar(
            select(PasswordCredential).where(PasswordCredential.user_id == user.id)
        )
        if cred is not None and cred.hash == stored:
            cred.hash = new_hash
    return await _second_step(db, key, user, now=now)


async def start_external_login(
    db: AsyncSession, key: bytes, user: User, *, ip: str | None
) -> LoginStarted:
    """Step 1 with an external account (OIDC) already checked and linked to ``user``: the same
    refusals as after a correct password, then the second step."""
    now = clock.utcnow()
    state = await lockout.hold(db, user.id)
    await db.refresh(user)
    if user.disabled or lockout.is_locked(state, now=now):
        await audit.record(
            db,
            action="auth.login",
            outcome=Outcome.FAILURE,
            actor=user.id,
            actor_name=user.username,
            ip=ip,
            detail={"reason": "disabled" if user.disabled else "locked", "method": "oidc"},
        )
        await db.commit()
        raise AuthError(LOGIN_FAILED, code="login_failed")
    return await _second_step(db, key, user, now=now)


async def _second_step(db: AsyncSession, key: bytes, user: User, *, now: datetime) -> LoginStarted:
    otpauth = None
    if await mfa.is_enrolled(db, user.id):
        purpose = MfaPurpose.LOGIN
    else:
        purpose = MfaPurpose.ENROL
        secret = await mfa.start_enrolment(db, user, key)
        otpauth = totp.provisioning_uri(secret, user.username)
    challenge = await mfa.new_challenge(db, user.id, purpose, now=now)
    await db.commit()
    return LoginStarted(challenge.id, purpose, otpauth)


async def _fail_code(
    db: AsyncSession, user: User, state: LoginState, challenge: MfaChallenge, *, ip: str | None
) -> AuthError:
    now = clock.utcnow()
    locked = await lockout.register_failure(db, user, state, now=now, ip=ip)
    exhausted = challenge.attempts >= MfaChallenge.MAX_ATTEMPTS
    if locked or exhausted:
        await mfa.drop_challenge(db, challenge.id)
    await audit.record(
        db,
        action="auth.mfa",
        outcome=Outcome.FAILURE,
        actor=user.id,
        actor_name=user.username,
        ip=ip,
        detail={"purpose": challenge.purpose},
    )
    await db.commit()
    if locked:
        return AuthError(LOCKED, status=423, code="account_locked")
    if exhausted:
        return AuthError(CHALLENGE_GONE, status=410, code="challenge_gone")
    return AuthError(CODE_FAILED, code="code_rejected")


@dataclass(frozen=True, repr=False)
class _Attempt:
    """What the slow part of :func:`complete_mfa` needs, read in its first transaction."""

    user_id: UUID
    purpose: str
    enrol_code_valid: bool = False
    recovery_candidates: list[tuple[UUID, str]] | None = None


async def _refuse(
    db: AsyncSession, challenge_id: UUID, message: str, status: int, code: str
) -> AuthError:
    await mfa.drop_challenge(db, challenge_id)
    await db.commit()
    return AuthError(message, status=status, code=code)


async def _usable(
    db: AsyncSession,
    challenge_id: UUID,
    found: tuple[MfaChallenge | None, User | None, LoginState | None],
    *,
    now: datetime,
) -> tuple[MfaChallenge, User, LoginState]:
    """The challenge, user and login state if the login can go on; else drop the challenge
    and raise."""
    challenge, user, state = found
    if challenge is None or user is None or state is None or user.disabled:
        raise await _refuse(db, challenge_id, CHALLENGE_GONE, 410, "challenge_gone")
    if lockout.is_locked(state, now=now):
        raise await _refuse(db, challenge_id, LOCKED, 423, "account_locked")
    return challenge, user, state


async def _count_attempt(
    db: AsyncSession, key: bytes, challenge_id: UUID, code: str, *, now: datetime
) -> _Attempt:
    """First transaction of :func:`complete_mfa`: count the attempt on the challenge (so at
    most :attr:`MfaChallenge.MAX_ATTEMPTS` codes are ever checked, even in parallel) and read
    what the slow checks need. Committed."""
    # Lock order as in start_login: login state first, then the challenge.
    user_id = await db.scalar(select(MfaChallenge.user_id).where(MfaChallenge.id == challenge_id))
    state = await lockout.hold(db, user_id) if user_id is not None else None
    taken = await mfa.take_attempt(db, challenge_id, now=now)
    owner = await db.get(User, taken.user_id) if taken is not None else None
    challenge, user, _state = await _usable(db, challenge_id, (taken, owner, state), now=now)
    cred = await mfa.get_totp(db, user.id)
    attempt = _Attempt(user.id, challenge.purpose)
    if challenge.purpose == MfaPurpose.ENROL.value:
        valid = (
            cred is not None
            and cred.confirmed_at is None
            and mfa.match_code(cred, key, code, now=now) is not None
        )
        attempt = _Attempt(user.id, challenge.purpose, enrol_code_valid=valid)
    elif cred is not None and cred.confirmed_at is not None and totp.normalize_code(code) is None:
        candidates = await mfa.unused_recovery_codes(db, user.id)
        attempt = _Attempt(user.id, challenge.purpose, recovery_candidates=candidates)
    await db.commit()
    return attempt


async def complete_mfa(
    db: AsyncSession,
    key: bytes,
    challenge_id: UUID,
    code: str,
    *,
    ip: str | None,
    user_agent: str | None,
) -> LoginCompleted:
    """Step 2 (see module docstring).

    Three phases, so that no Argon2 work runs while a transaction (on SQLite: the database
    write lock) is open: count the attempt and read what is needed (committed); hash new
    recovery codes (enrolment with a valid code) or check a recovery code, outside any
    transaction; then decide on the locked login state and spend the code with a conditional
    update. Raises :class:`passwords.HasherBusyError` when too many recovery code checks run.
    """
    attempt = await _count_attempt(db, key, challenge_id, code, now=clock.utcnow())

    new_codes = await mfa.hash_recovery_codes() if attempt.enrol_code_valid else None
    recovery_id = (
        await mfa.match_recovery_code(attempt.recovery_candidates, code, reject_when_busy=True)
        if attempt.recovery_candidates is not None
        else None
    )

    now = clock.utcnow()
    held = await lockout.hold(db, attempt.user_id)
    taken = await db.get(MfaChallenge, challenge_id, populate_existing=True)
    owner = await db.get(User, attempt.user_id, populate_existing=True)
    challenge, user, state = await _usable(db, challenge_id, (taken, owner, held), now=now)

    cred = await mfa.get_totp(db, user.id)
    method = "totp"
    if attempt.purpose == MfaPurpose.ENROL.value:
        ok = (
            new_codes is not None
            and cred is not None
            and cred.confirmed_at is None
            and await mfa.check_code(db, cred, key, code, now=now)
        )
        if ok and cred is not None and new_codes is not None:
            cred.confirmed_at = now
            await mfa.store_recovery_codes(db, user.id, new_codes)
    elif cred is None or cred.confirmed_at is None:
        ok = False
    elif attempt.recovery_candidates is not None:
        method = "recovery-code"
        ok = recovery_id is not None and await mfa.spend_recovery_code(db, recovery_id, now=now)
    else:
        ok = await mfa.check_code(db, cred, key, code, now=now)
    if not ok:
        raise await _fail_code(db, user, state, challenge, ip=ip)

    await mfa.drop_challenge(db, challenge.id)
    await lockout.reset(db, state)
    _session, token = await sessions.create_session(
        db, user.id, now=now, ip=ip, user_agent=user_agent
    )
    detail: dict[str, object] = {"method": method}
    if new_codes is not None:
        detail["enrolled"] = True
    if method == "recovery-code":
        detail["codes_left"] = await mfa.recovery_codes_left(db, user.id)
    await audit.record(
        db,
        action="auth.login",
        actor=user.id,
        actor_name=user.username,
        ip=ip,
        detail=detail,
    )
    await db.commit()
    return LoginCompleted(user, token, new_codes.codes if new_codes is not None else None)
