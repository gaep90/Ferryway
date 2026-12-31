"""First-install wizard: a state machine persisted in the ``settings`` table.

Steps, in order (the current one is :data:`SETUP_STEP`)::

    admin -> admin_totp -> master_key -> master_key_confirm -> globals -> finish -> (ready)

Each step function checks it is the current step (else :class:`WizardError` 409), does its
work, advances the step and commits, so a restart resumes at the same step. The only thing a
restart loses is the master key text, which is never shown again. ``admin`` may be repeated
while its TOTP is not confirmed (it replaces the pending admin). ``master_key`` may be
repeated from any later step while the master key file does not exist (the user deleted it
because the key text was lost before it was saved): it generates a new key and goes back to
``master_key_confirm``; :func:`status_step` then reports ``master_key``. Until the groups are
confirmed the user may also ask for a new key, which replaces the file.

Until setup finishes the first admin's TOTP secret is encrypted with a temporary *setup key*
(32 random bytes, file :attr:`Settings.setup_key_file`, mode 0600), so a new master key never
has to re-encrypt anything. ``finish`` re-encrypts the secret with the db-secrets key and
deletes the setup key.

Slow Argon2 work (the admin password, recovery codes) runs between transactions; wizard calls
are serialised by the API (one at a time), so the state read before it is still current.
"""

import asyncio
import enum
import hmac
import ipaddress
import logging
import re
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, clock, settings_store
from ferryway_central.auth import accounts, mfa
from ferryway_central.config import Settings
from ferryway_central.db.models import Language, Role, TotpCredential, User
from ferryway_central.runtime import Runtime
from ferryway_central.schedule.times import known_zones
from ferryway_central.security import keys, pki, totp
from ferryway_central.settings_store import SettingDef

log = logging.getLogger(__name__)


class Step(enum.StrEnum):
    ADMIN = "admin"
    ADMIN_TOTP = "admin_totp"
    MASTER_KEY = "master_key"
    MASTER_KEY_CONFIRM = "master_key_confirm"
    GLOBALS = "globals"
    FINISH = "finish"


SETUP_STEP = SettingDef[str]("setup.step", str, Step.ADMIN.value)
SETUP_ADMIN_ID = SettingDef[UUID | None]("setup.admin_id", UUID | None, None)
SETUP_CONFIRM_GROUPS = SettingDef[list[int]]("setup.confirm_groups", list[int], [])

CONFIRM_GROUP_COUNT = 2
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


class WizardError(Exception):
    """A wizard request was refused; the message is safe to show, ``code`` is a stable machine
    code (also the ``reason`` of the failure audit entry)."""

    def __init__(self, message: str, status: int = 409, *, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


# --- state -----------------------------------------------------------------------------


async def current_step(db: AsyncSession) -> Step:
    return Step(await settings_store.get(db, SETUP_STEP))


async def confirm_groups(db: AsyncSession) -> list[int]:
    return await settings_store.get(db, SETUP_CONFIRM_GROUPS)


_AFTER_KEY = (Step.MASTER_KEY_CONFIRM, Step.GLOBALS, Step.FINISH)


async def status_step(db: AsyncSession, settings: Settings) -> Step:
    """The step the wizard shows: ``master_key`` again when the key file is gone."""
    step = await current_step(db)
    if step in _AFTER_KEY and not settings.key_file.exists():
        return Step.MASTER_KEY
    return step


async def _expect(db: AsyncSession, *allowed: Step) -> Step:
    if await settings_store.get(db, settings_store.SETUP_COMPLETED):
        raise WizardError("setup already completed", code="setup_completed")
    step = await current_step(db)
    if step not in allowed:
        raise WizardError(
            f"this setup step is not available now; the current step is {step}",
            code="wrong_step",
        )
    return step


async def _admin(db: AsyncSession) -> User:
    admin_id = await settings_store.get(db, SETUP_ADMIN_ID)
    user = await db.get(User, admin_id) if admin_id is not None else None
    if user is None:
        raise WizardError(
            "the setup admin is missing; restart the setup wizard", status=500, code="admin_missing"
        )
    return user


def _key_loaded(runtime: Runtime) -> keys.KeySet:
    """The master key, which must also still be on disk (else the central could not start)."""
    if runtime.keys is None or not runtime.settings.key_file.exists():
        raise WizardError(
            f"the master key file {runtime.settings.key_file} is missing; "
            "generate a new master key (go back to the master key step)",
            code="master_key_missing",
        )
    return runtime.keys


async def _audit(db: AsyncSession, action: str, user: User, ip: str | None, **kwargs: Any) -> None:
    await audit.record(db, action=action, actor=user.id, actor_name=user.username, ip=ip, **kwargs)


async def _advance(db: AsyncSession, step: Step) -> None:
    await settings_store.set_value(db, SETUP_STEP, step.value)


# --- setup key -------------------------------------------------------------------------


def _setup_key(settings: Settings, *, create: bool) -> bytes | None:
    """With ``create`` it may write the file (fsync): then run it in a thread, outside
    transactions."""
    path = settings.setup_key_file
    if path.exists():
        return keys.read_master_key_file(path)
    if not create:
        return None
    key = keys.generate_master_key()
    keys.write_master_key_file(path, key)
    return key


async def _write_key_file(path: Path, master: bytes) -> None:
    """Write the master key file in a thread (fsync). Cancelled, at any point and any number of
    times, no file is left behind: the state that goes with it is not saved. The thread itself
    removes a file it finishes writing after the cancellation, so nothing waits for it."""
    guard = threading.Lock()
    written = abandoned = False

    def write() -> None:
        nonlocal written
        keys.write_master_key_file(path, master)
        with guard:
            if abandoned:
                path.unlink(missing_ok=True)
            else:
                written = True

    try:
        await asyncio.to_thread(write)
    except asyncio.CancelledError:
        with guard:
            abandoned = True
            if written:
                path.unlink(missing_ok=True)
        raise


def drop_setup_key(settings: Settings) -> None:
    settings.setup_key_file.unlink(missing_ok=True)


# --- steps -----------------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class AdminCreated:
    user_id: UUID
    secret: str
    otpauth: str


async def create_admin(
    db: AsyncSession, settings: Settings, *, username: str, password: str, ip: str | None
) -> AdminCreated:
    """Step ``admin``: create the first admin (disabled until the end) and start TOTP enrolment."""
    await _expect(db, Step.ADMIN, Step.ADMIN_TOTP)
    await db.commit()
    accounts.check_username(username)
    password_hash = await accounts.new_password_hash(password)  # slow: between transactions
    key = await asyncio.to_thread(_setup_key, settings, create=True)  # fsync: same
    assert key is not None
    step = await _expect(db, Step.ADMIN, Step.ADMIN_TOTP)
    if step is Step.ADMIN_TOTP:
        previous = await settings_store.get(db, SETUP_ADMIN_ID)
        if previous is not None:
            await db.execute(delete(User).where(User.id == previous))
            await db.flush()
    user = await accounts.create_user(
        db, username=username, password_hash=password_hash, role=Role.ADMIN, disabled=True
    )
    secret = await mfa.start_enrolment(db, user, key)
    await settings_store.set_value(db, SETUP_ADMIN_ID, user.id)
    await _advance(db, Step.ADMIN_TOTP)
    await audit.record(
        db,
        action="setup.admin",
        actor=user.id,
        actor_name=user.username,
        ip=ip,
        target=f"user:{user.id}",
    )
    await db.commit()
    return AdminCreated(user.id, secret, totp.provisioning_uri(secret, user.username))


async def confirm_admin_totp(
    db: AsyncSession, settings: Settings, *, code: str, ip: str | None
) -> list[str]:
    """Step ``admin_totp``: check a code from the new authenticator; returns recovery codes."""
    key = _setup_key(settings, create=False)

    async def pending() -> tuple[User, TotpCredential]:
        await _expect(db, Step.ADMIN_TOTP)
        user = await _admin(db)
        cred = await mfa.get_totp(db, user.id)
        if key is None or cred is None:
            raise WizardError(
                "the pending admin enrolment was lost; create the admin again",
                code="enrolment_lost",
            )
        return user, cred

    def wrong_code() -> WizardError:
        return WizardError(
            "wrong code; enter the current code shown by your authenticator app",
            status=422,
            code="code_rejected",
        )

    _user, cred = await pending()
    assert key is not None
    valid = mfa.match_code(cred, key, code, now=clock.utcnow()) is not None
    await db.commit()
    if not valid:
        raise wrong_code()
    new_codes = await mfa.hash_recovery_codes()  # slow: between transactions
    user, cred = await pending()
    if not await mfa.check_code(db, cred, key, code, now=clock.utcnow()):
        raise wrong_code()
    cred.confirmed_at = clock.utcnow()
    await mfa.store_recovery_codes(db, user.id, new_codes)
    await _advance(db, Step.MASTER_KEY)
    await _audit(db, "setup.admin_totp", user, ip)
    await db.commit()
    return new_codes.codes


@dataclass(frozen=True, repr=False)
class MasterKeyCreated:
    text: str
    confirm_groups: list[int]


async def generate_master_key(
    db: AsyncSession, runtime: Runtime, *, ip: str | None, replace: bool = False
) -> MasterKeyCreated:
    """Step ``master_key``: create the key, write the file, return the text (shown once).

    Also allowed after this step while the key file does not exist (see the module docstring).
    ``replace``: a new key instead of the one waiting for its check; nothing is encrypted with
    that one yet.
    """
    settings = runtime.settings
    allowed = (Step.MASTER_KEY_CONFIRM,) if replace else (Step.MASTER_KEY, *_AFTER_KEY)
    step = await _expect(db, *allowed)
    exists = WizardError(
        f"a master key file already exists at {settings.key_file} and its text is never shown "
        "again; if you did not save it, copy the key from that file on the server, or delete "
        "the file and generate a new key",
        code="master_key_exists",
    )
    if settings.key_file.exists() and not replace:
        raise exists
    user = await _admin(db)
    master = keys.generate_master_key()
    keyset = keys.KeySet(master)
    rng = secrets.SystemRandom()
    groups = sorted(rng.sample(range(1, len(keys.key_groups(master)) + 1), CONFIRM_GROUP_COUNT))
    await settings_store.set_value(db, SETUP_CONFIRM_GROUPS, groups)
    await _advance(db, Step.MASTER_KEY_CONFIRM)
    detail = {"regenerated": True} if step is not Step.MASTER_KEY else None
    await _audit(db, "setup.master_key", user, ip, detail=detail)
    # The replaced file is set aside until the new state is saved. A crash in between leaves no
    # key file or an unshown key: either way the wizard can create a new one.
    aside = settings.key_file.with_name(settings.key_file.name + ".replaced")
    if replace and settings.key_file.exists():
        settings.key_file.replace(aside)
    try:
        try:
            await _write_key_file(settings.key_file, master)
        except FileExistsError:
            raise exists from None
        try:
            await db.commit()
        except BaseException:
            settings.key_file.unlink(missing_ok=True)  # never used: the state was not saved
            raise
    except BaseException:
        if aside.exists() and not settings.key_file.exists():
            aside.replace(settings.key_file)
        raise
    aside.unlink(missing_ok=True)
    runtime.set_keys(keyset)
    log.info("master key generated and written to %s", settings.key_file)
    return MasterKeyCreated(keys.encode_master_key(master), groups)


def _compact(text: str) -> str:
    return "".join(text.split()).replace("-", "").upper()


async def confirm_master_key(
    db: AsyncSession, runtime: Runtime, *, groups: dict[int, str], ip: str | None
) -> None:
    """Step ``master_key_confirm``: the user retypes the requested groups (1-based)."""
    await _expect(db, Step.MASTER_KEY_CONFIRM)
    keyset = _key_loaded(runtime)
    wanted = await confirm_groups(db)
    if sorted(groups) != wanted:
        raise WizardError(
            f"retype exactly the groups {wanted} of the master key",
            status=422,
            code="groups_invalid",
        )
    actual = keys.key_groups(keyset.master)
    ok = True
    for index in wanted:
        ok &= hmac.compare_digest(_compact(groups[index]).encode(), actual[index - 1].encode())
    if not ok:
        raise WizardError(
            "the retyped groups do not match the master key; check the copy you saved",
            status=422,
            code="key_mismatch",
        )
    user = await _admin(db)
    await settings_store.reset(db, SETUP_CONFIRM_GROUPS)
    await _advance(db, Step.GLOBALS)
    await audit.record(
        db, action="setup.master_key_confirm", actor=user.id, actor_name=user.username, ip=ip
    )
    await db.commit()


def check_host(host: str) -> str:
    """A DNS name or an IP address, as agents will use it."""
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not _HOSTNAME_RE.match(host):
        raise WizardError(
            "the agent host must be a DNS name or an IP address (letters, digits, '-' and '.')",
            status=422,
            code="host_invalid",
        )
    return host.lower()


def check_timezone(name: str) -> str:
    if name not in known_zones():
        raise WizardError(
            "unknown time zone; use an IANA name such as Europe/Rome",
            status=422,
            code="timezone_invalid",
        )
    return name


async def set_globals(
    db: AsyncSession,
    *,
    agent_host: str,
    agent_port: int,
    timezone: str,
    language: Language,
    ip: str | None,
) -> None:
    """Step ``globals``: address agents use to reach the central, time zone, language."""
    await _expect(db, Step.GLOBALS, Step.FINISH)
    host = check_host(agent_host)
    if not 1 <= agent_port <= 65535:
        raise WizardError(
            "the agent port must be between 1 and 65535", status=422, code="port_invalid"
        )
    tz = check_timezone(timezone)
    user = await _admin(db)
    await settings_store.set_value(db, settings_store.AGENT_HOST, host)
    await settings_store.set_value(db, settings_store.AGENT_PORT, agent_port)
    await settings_store.set_value(db, settings_store.TIMEZONE, tz)
    await settings_store.set_value(db, settings_store.LANGUAGE, language.value)
    user.language = language.value
    await _advance(db, Step.FINISH)
    await audit.record(
        db,
        action="setup.globals",
        actor=user.id,
        actor_name=user.username,
        ip=ip,
        detail={
            "agent_host": host,
            "agent_port": agent_port,
            "timezone": tz,
            "language": language.value,
        },
    )
    await db.commit()


async def finish(db: AsyncSession, runtime: Runtime, *, ip: str | None) -> str:
    """Step ``finish``: create the CA, enable the admin, leave setup mode. Returns the CA
    fingerprint."""
    await _expect(db, Step.FINISH)
    keyset = _key_loaded(runtime)
    user = await _admin(db)
    setup_key = _setup_key(runtime.settings, create=False)
    cred = await mfa.get_totp(db, user.id)
    if setup_key is None or cred is None:
        raise WizardError(
            "the temporary setup key file is missing, so the admin's authenticator cannot be "
            "read; delete the database and the key files and start the setup again",
            status=500,
            code="setup_key_missing",
        )
    mfa.reseal(cred, setup_key, keyset.db_secrets)
    ca = pki.create_ca()
    await pki.store_ca(db, keyset.db_secrets, ca)
    user.disabled = False
    await settings_store.set_value(db, settings_store.SETUP_COMPLETED, True)
    for definition in (SETUP_STEP, SETUP_ADMIN_ID, SETUP_CONFIRM_GROUPS):
        await settings_store.reset(db, definition)
    fingerprint = pki.fingerprint(ca.cert)
    await audit.record(
        db,
        action="setup.finish",
        actor=user.id,
        actor_name=user.username,
        ip=ip,
        detail={"ca_fingerprint": fingerprint},
    )
    await db.commit()
    runtime.finish_setup()
    drop_setup_key(runtime.settings)
    log.info("setup completed; setup code invalidated")
    return fingerprint
