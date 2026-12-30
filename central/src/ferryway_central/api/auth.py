"""Login, logout and the current user's own account (``/api/v1/auth``)."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, clock
from ferryway_central.api.schemas import Code, Input, MeOut, OverviewPrefs, Secret, Username
from ferryway_central.auth import accounts, flow, lockout, mfa, oidc, sessions
from ferryway_central.auth.accounts import AccountError
from ferryway_central.auth.deps import (
    CurrentContext,
    CurrentUser,
    Db,
    StepUpCode,
    client_ip,
    require_ready,
    require_step_up,
)
from ferryway_central.config import Settings
from ferryway_central.db.models import Language, MfaPurpose, Outcome, User
from ferryway_central.deps import get_keys, get_runtime, get_settings
from ferryway_central.runtime import Runtime
from ferryway_central.security import passwords
from ferryway_central.security.keys import KeySet

router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(require_ready)])

Keys = Annotated[KeySet, Depends(get_keys)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


async def _me(db: AsyncSession, user: User) -> MeOut:
    return MeOut.of(
        user,
        mfa_enrolled=await mfa.is_enrolled(db, user.id),
        oidc_linked=user.id in await oidc.linked_users(db),
        has_password=await flow.password_hash(db, user.id) is not None,
    )


class LoginIn(Input):
    username: Username
    password: Secret


class LoginOut(BaseModel):
    challenge_id: UUID
    purpose: MfaPurpose
    otpauth: str | None = None


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


@contextmanager
def _limited(runtime: Runtime, ip: str | None) -> Iterator[None]:
    """Refuse clients with too many recent failures (before any password check) and count
    the failures of this request."""
    if runtime.login_limiter.blocked(ip):
        raise flow.AuthError(
            "too many failed sign-ins from this address or on this central; "
            "wait 15 minutes, then try again",
            status=429,
            code="too_many_sign_ins",
        )
    try:
        yield
    except flow.AuthError:
        runtime.login_limiter.add(ip)
        raise


@router.post("/login")
async def login(
    body: LoginIn, request: Request, db: Db, keys: Keys, runtime: RuntimeDep
) -> LoginOut:
    ip = client_ip(request)
    with _limited(runtime, ip):
        started = await flow.start_login(db, keys.db_secrets, body.username, body.password, ip=ip)
    return LoginOut(
        challenge_id=started.challenge_id, purpose=started.purpose, otpauth=started.otpauth
    )


class MfaIn(Input):
    challenge_id: UUID
    code: Code


class MfaOut(BaseModel):
    user: MeOut
    recovery_codes: list[str] | None = None


@router.post("/mfa")
async def complete_mfa(
    body: MfaIn,
    request: Request,
    response: Response,
    db: Db,
    keys: Keys,
    settings: SettingsDep,
    runtime: RuntimeDep,
) -> MfaOut:
    ip = client_ip(request)
    with _limited(runtime, ip):
        done = await flow.complete_mfa(
            db,
            keys.db_secrets,
            body.challenge_id,
            body.code,
            ip=ip,
            user_agent=request.headers.get("user-agent"),
        )
    sessions.set_cookie(response, done.token, secure=settings.cookie_secure)
    return MfaOut(user=await _me(db, done.user), recovery_codes=done.recovery_codes)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request, response: Response, ctx: CurrentContext, db: Db, settings: SettingsDep
) -> None:
    ctx.session.revoked_at = clock.utcnow()
    await audit.record(
        db,
        action="auth.logout",
        actor=ctx.user.id,
        actor_name=ctx.user.username,
        ip=client_ip(request),
    )
    await db.commit()
    sessions.clear_cookie(response, secure=settings.cookie_secure)


@router.get("/me")
async def me(user: CurrentUser, db: Db) -> MeOut:
    return await _me(db, user)


class MeIn(Input):
    """What to change: the language, the Overview, or both."""

    language: Language | None = None
    overview: OverviewPrefs | None = None

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.language is None and self.overview is None:
            raise ValueError("nothing to change")
        return self


@router.patch("/me")
async def update_me(body: MeIn, request: Request, user: CurrentUser, db: Db) -> MeOut:
    if body.overview is not None:
        # How a page looks: saved at every change, so not worth an audit entry each.
        user.overview_prefs = body.overview.model_dump()
    if body.language is not None:
        user.language = body.language.value
        await audit.record(
            db,
            action="user.update_self",
            actor=user.id,
            actor_name=user.username,
            target=f"user:{user.id}",
            ip=client_ip(request),
            detail={"language": body.language.value},
        )
    await db.commit()
    return await _me(db, user)


class PasswordIn(Input):
    current: Secret
    new: Secret


@router.post(
    "/me/password",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_step_up)],
)
async def change_password(
    body: PasswordIn, request: Request, ctx: CurrentContext, step_up: StepUpCode, db: Db
) -> None:
    """Change the own password; every other session of the user is closed. A wrong current
    password counts towards the lockout; refused requests do not spend the step-up code."""
    user, ip = ctx.user, client_ip(request)
    actor = (user.id, user.username)

    async def refuse(err: AccountError) -> AccountError:
        await db.rollback()
        if err.code == "current_password_wrong":
            state = await lockout.hold(db, actor[0])
            locked_user = await db.get(User, actor[0])
            assert locked_user is not None
            await lockout.register_failure(db, locked_user, state, now=clock.utcnow(), ip=ip)
        await audit.record(
            db,
            action="user.password",
            outcome=Outcome.FAILURE,
            actor=actor[0],
            actor_name=actor[1],
            target=f"user:{actor[0]}",
            ip=ip,
            detail={"reason": err.code},
        )
        await db.commit()
        return err

    # Slow checks first, outside any transaction.
    try:
        new_hash = await accounts.new_password_hash(body.new)
    except AccountError as err:
        raise await refuse(err) from None
    cred_hash = await flow.password_hash(db, actor[0])
    await db.commit()
    if cred_hash is None or not await passwords.verify_async(cred_hash, body.current):
        raise await refuse(
            AccountError("the current password is wrong", status=422, code="current_password_wrong")
        )
    await accounts.set_password_hash(db, actor[0], new_hash)
    await sessions.revoke_all(db, actor[0], now=clock.utcnow(), keep=ctx.session.id)
    await step_up.spend(db)
    await audit.record(
        db,
        action="user.password",
        actor=actor[0],
        actor_name=actor[1],
        target=f"user:{actor[0]}",
        ip=ip,
    )
    await db.commit()
