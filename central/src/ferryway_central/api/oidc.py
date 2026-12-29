"""OIDC sign-in (docs/dev/phase3-sign-in-design.md): the sign-in itself, the link between a user
and their external account, and the provider's settings."""

from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, clock, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth import accounts, flow, oidc
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentContext,
    Db,
    StepUpCode,
    client_ip,
    current_context,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.config import Settings
from ferryway_central.db.models import (
    ExternalIdentity,
    Language,
    OidcProvider,
    Outcome,
    Role,
    User,
)
from ferryway_central.deps import get_keys, get_runtime, get_settings
from ferryway_central.runtime import Runtime
from ferryway_central.security import crypto
from ferryway_central.security.keys import KeySet

router = APIRouter(tags=["oidc"], dependencies=[Depends(require_ready)])

Keys = Annotated[KeySet, Depends(get_keys)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]

COOKIE = "ferryway_oidc"
COOKIE_PATH = "/api/v1/auth"


def _origin(request: Request) -> str:
    """Scheme and host the browser shows, from ``Origin`` (sent with every POST). A false one
    leads nowhere: the provider only accepts the return addresses registered with it."""
    value = request.headers.get("Origin", "")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path:
        raise oidc.OidcError("the Origin header is missing", code="oidc_origin", status=422)
    return value


class Methods(BaseModel):
    oidc: str | None
    """Name of the provider for the button of the sign-in page; null: off."""


@router.get("/auth/methods")
async def methods(db: Db) -> Methods:
    found = await oidc.provider(db)
    return Methods(oidc=found.name if found is not None and found.enabled else None)


class Departure(BaseModel):
    url: str


async def _depart(
    request: Request,
    response: Response,
    db: AsyncSession,
    keys: KeySet,
    settings: Settings,
    user_id: UUID | None = None,
) -> Departure:
    origin = _origin(request)
    row = await oidc.enabled_provider(db)
    await db.commit()  # nothing stays open during the call
    async with oidc.Client(row.issuer, ca_pem=row.ca_pem) as client:
        endpoints = await client.discover()
    attempt, url = oidc.begin(
        endpoints,
        client_id=row.client_id,
        origin=origin,
        purpose="link" if user_id else "login",
        user_id=user_id,
        now=clock.utcnow(),
    )
    response.set_cookie(
        COOKIE,
        attempt.seal(keys.db_secrets),
        max_age=int(oidc.ATTEMPT_TTL.total_seconds()),
        httponly=True,
        samesite="strict",
        secure=settings.cookie_secure,
        path=COOKIE_PATH,
    )
    return Departure(url=url)


def _check_limit(runtime: Runtime, ip: str | None) -> None:
    if runtime.login_limiter.blocked(ip):
        raise flow.AuthError(
            "too many failed sign-ins from this address or on this central; "
            "wait 15 minutes, then try again",
            status=429,
            code="too_many_sign_ins",
        )


@router.post("/auth/oidc/start")
async def start(
    request: Request,
    response: Response,
    db: Db,
    keys: Keys,
    settings: SettingsDep,
    runtime: RuntimeDep,
) -> Departure:
    _check_limit(runtime, client_ip(request))
    return await _depart(request, response, db, keys, settings)


@router.post("/auth/me/oidc", dependencies=[Depends(require_step_up)])
async def start_link(
    request: Request,
    response: Response,
    ctx: CurrentContext,
    step_up: StepUpCode,
    db: Db,
    keys: Keys,
    settings: SettingsDep,
) -> Departure:
    """Link the signed-in user's external account: the browser goes to the provider and back."""
    departure = await _depart(request, response, db, keys, settings, ctx.user.id)
    await step_up.spend(db)
    await db.commit()
    return departure


class CallbackIn(Input):
    code: Annotated[str, Field(min_length=1, max_length=4096)]
    state: Annotated[str, Field(min_length=1, max_length=256)]


class CallbackOut(BaseModel):
    purpose: Literal["login", "enrol", "linked"]
    challenge_id: UUID | None = None
    otpauth: str | None = None


async def _refused(
    db: AsyncSession, request: Request, action: str, reason: str, user: User | None = None
) -> None:
    await audit.record(
        db,
        action=action,
        outcome=Outcome.FAILURE,
        actor=user.id if user else audit.SYSTEM,
        actor_name=user.username if user else None,
        ip=client_ip(request),
        detail={"reason": reason, "method": "oidc"},
    )
    await db.commit()


@router.post("/auth/oidc/callback")
async def callback(
    body: CallbackIn,
    request: Request,
    response: Response,
    db: Db,
    keys: Keys,
    settings: SettingsDep,
    runtime: RuntimeDep,
) -> CallbackOut:
    """What the provider sent the browser back with. A sign-in goes on with the second step, as
    after a correct password; a link ends here."""
    ip = client_ip(request)
    _check_limit(runtime, ip)
    now = clock.utcnow()
    attempt = oidc.Attempt.open(
        keys.db_secrets, request.cookies.get(COOKIE), state=body.state, now=now
    )
    row = await oidc.enabled_provider(db)
    secret = crypto.unseal(keys.db_secrets, row, "client_secret").decode("utf-8")
    await db.commit()
    action = "auth.login" if attempt.purpose == "login" else "user.link_oidc"
    try:
        async with oidc.Client(row.issuer, ca_pem=row.ca_pem) as client:
            endpoints = await client.discover()
            if endpoints.issuer != attempt.issuer:
                raise oidc.OidcError(
                    "the provider changed meanwhile; start again", code="oidc_expired", status=410
                )
            identity = await client.identify(
                endpoints,
                attempt,
                client_id=row.client_id,
                client_secret=secret,
                code=body.code,
                now=now,
            )
            user = await _linked_to(db, endpoints.issuer, identity.subject)
            await db.commit()
            name = None
            if user is None and attempt.purpose == "login" and row.create_users:
                name = await client.username(endpoints, identity)
    except oidc.OidcError as err:
        if err.code == "oidc_refused":
            runtime.login_limiter.add(ip)
        await _refused(db, request, action, err.code)
        raise
    response.delete_cookie(
        COOKIE, httponly=True, samesite="strict", secure=settings.cookie_secure, path=COOKIE_PATH
    )
    key = oidc.provider_key(endpoints.issuer)
    if attempt.purpose == "link":
        await _link(db, request, attempt, key, identity.subject)
        return CallbackOut(purpose="linked")
    if name is not None:
        user = await _create(db, request, name, key, identity.subject)
    if user is None:
        runtime.login_limiter.add(ip)
        await _refused(db, request, action, "oidc_not_linked")
        raise oidc.OidcError(
            "this external account is not linked to a Ferryway user",
            code="oidc_not_linked",
            status=401,
        )
    try:
        started = await flow.start_external_login(db, keys.db_secrets, user, ip=ip)
    except flow.AuthError:
        runtime.login_limiter.add(ip)
        raise
    return CallbackOut(
        purpose=started.purpose.value, challenge_id=started.challenge_id, otpauth=started.otpauth
    )


async def _linked_to(db: AsyncSession, issuer: str, subject: str) -> User | None:
    found: User | None = await db.scalar(
        select(User)
        .join(ExternalIdentity, ExternalIdentity.user_id == User.id)
        .where(
            ExternalIdentity.provider == oidc.provider_key(issuer),
            ExternalIdentity.subject == subject,
        )
    )
    return found


async def _create(
    db: AsyncSession, request: Request, username: str, key: str, subject: str
) -> User:
    """The user of an external account seen for the first time: an observer without a password.
    A taken name is refused, never linked: the provider's users may be able to choose theirs."""
    language = Language(await settings_store.get(db, settings_store.LANGUAGE))
    try:
        user = await accounts.add_user(db, username=username, role=Role.OBSERVER, language=language)
        db.add(ExternalIdentity(user_id=user.id, provider=key, subject=subject))
        await db.flush()
    except (accounts.AccountError, IntegrityError):
        # Also two first sign-ins of the same account at once: the second starts again.
        await db.rollback()
        await _refused(db, request, "user.create", "oidc_username_taken")
        raise oidc.OidcError(
            "a user with this name already exists", code="oidc_username_taken", status=409
        ) from None
    await audit.record(
        db,
        action="user.create",
        actor=audit.SYSTEM,
        target=f"user:{user.id}",
        ip=client_ip(request),
        detail={"username": user.username, "role": user.role, "method": "oidc"},
    )
    await db.commit()
    return user


async def _link(
    db: AsyncSession, request: Request, attempt: oidc.Attempt, key: str, subject: str
) -> None:
    """Only into the session of the user who started, still signed in."""
    ctx = await current_context(request, db, None)
    user = ctx.user
    if str(user.id) != attempt.user_id:
        await _refused(db, request, "user.link_oidc", "oidc_expired", user)
        raise oidc.OidcError(
            "the link was started by another user; start again", code="oidc_expired", status=410
        )
    try:
        # One external account per user: a new link takes the place of the old one.
        await db.execute(delete(ExternalIdentity).where(ExternalIdentity.user_id == user.id))
        db.add(ExternalIdentity(user_id=user.id, provider=key, subject=subject))
        await db.flush()
    except IntegrityError:
        await db.rollback()
        await _refused(db, request, "user.link_oidc", "oidc_taken")
        raise oidc.OidcError(
            "this external account is linked to another user", code="oidc_taken", status=409
        ) from None
    await audit.record(
        db,
        action="user.link_oidc",
        actor=user.id,
        actor_name=user.username,
        target=f"user:{user.id}",
        ip=client_ip(request),
    )
    await db.commit()


async def _unlink(db: AsyncSession, request: Request, actor: User, target: UUID) -> None:
    if await flow.password_hash(db, target) is None:
        raise oidc.OidcError(
            "this user has no password: the external account is their only sign-in",
            code="oidc_only_sign_in",
            status=409,
        )
    await db.execute(delete(ExternalIdentity).where(ExternalIdentity.user_id == target))
    await audit.record(
        db,
        action="user.unlink_oidc",
        actor=actor.id,
        actor_name=actor.username,
        target=f"user:{target}",
        ip=client_ip(request),
    )
    await db.commit()


@router.delete(
    "/auth/me/oidc",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_step_up)],
)
async def unlink_me(request: Request, ctx: CurrentContext, step_up: StepUpCode, db: Db) -> None:
    await step_up.spend(db)
    await _unlink(db, request, ctx.user, ctx.user.id)


ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]


@router.delete(
    "/users/{user_id}/oidc", status_code=status.HTTP_204_NO_CONTENT, dependencies=ADMIN_STEP_UP
)
async def unlink_user(
    user_id: UUID, request: Request, admin: AdminUser, step_up: StepUpCode, db: Db
) -> None:
    if await db.get(User, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    await step_up.spend(db)
    await _unlink(db, request, admin, user_id)


# --- settings ----------------------------------------------------------------------------------


class ProviderOut(BaseModel):
    name: str
    issuer: str
    client_id: str
    ca_pem: str | None
    enabled: bool
    create_users: bool


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ProviderIn(Input):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    issuer: Annotated[str, StringConstraints(strip_whitespace=True, max_length=512)]
    client_id: Text
    client_secret: Annotated[str, Field(min_length=1, max_length=1024)] | None = None
    """null keeps the saved one, unless the issuer changes."""
    ca_pem: Annotated[str, Field(max_length=65536)] | None = None
    enabled: bool = True
    create_users: bool = True
    """The first sign-in of an unknown external account creates its user, an observer."""


def _shown(row: OidcProvider) -> ProviderOut:
    return ProviderOut(
        name=row.name,
        issuer=row.issuer,
        client_id=row.client_id,
        ca_pem=row.ca_pem,
        enabled=row.enabled,
        create_users=row.create_users,
    )


@router.get("/settings/oidc")
async def read_provider(_admin: AdminUser, db: Db) -> ProviderOut | None:
    row = await oidc.provider(db)
    return _shown(row) if row is not None else None


@router.put("/settings/oidc", dependencies=ADMIN_STEP_UP)
async def save_provider(
    body: ProviderIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    keys: Keys,
) -> ProviderOut:
    """Saved only once the provider answers (not asked when it is being switched off). Links
    belong to the issuer: they stay, and count again if it comes back."""
    row = await oidc.provider(db)
    await db.commit()
    issuer, ca_pem = body.issuer, (body.ca_pem or "").strip() or None
    async with oidc.Client(issuer, ca_pem=ca_pem) as client:
        if body.enabled:
            issuer = (await client.discover()).issuer
    if body.client_secret is None and (row is None or row.issuer != issuer):
        raise oidc.OidcError(
            "enter the client secret of this provider", code="oidc_secret_required", status=422
        )
    if row is None:
        row = OidcProvider(name=body.name, issuer=issuer, client_id=body.client_id)
    row.name, row.issuer, row.client_id = body.name, issuer, body.client_id
    row.ca_pem, row.enabled = ca_pem, body.enabled
    row.create_users = body.create_users
    if body.client_secret is not None:
        crypto.seal(keys.db_secrets, row, "client_secret", body.client_secret.encode("utf-8"))
    db.add(row)
    await step_up.spend(db)
    await audit.record(
        db,
        action="settings.oidc",
        actor=admin.id,
        actor_name=admin.username,
        ip=client_ip(request),
        detail={
            "issuer": row.issuer,
            "enabled": row.enabled,
            "create_users": row.create_users,
        },
    )
    await db.commit()
    return _shown(row)
