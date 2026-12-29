"""User management (``/api/v1/users``). Listing is open to every role; changes need the admin
role and a step-up code. Refused changes are audited too (outcome ``failure``, ``reason`` =
the error code)."""

from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select

from ferryway_central import audit, clock, settings_store
from ferryway_central.api.schemas import Input, Secret, Username, UserOut
from ferryway_central.auth import accounts, mfa, oidc, sessions
from ferryway_central.auth.accounts import AccountError
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.db.models import Language, Outcome, Role, TotpCredential, User

router = APIRouter(prefix="/users", tags=["users"], dependencies=[Depends(require_ready)])

ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]


async def _enrolled_ids(db: Db) -> set[UUID]:
    rows = await db.scalars(
        select(TotpCredential.user_id).where(TotpCredential.confirmed_at.is_not(None))
    )
    return set(rows)


async def _out(db: Db, user: User) -> UserOut:
    linked = user.id in await oidc.linked_users(db)
    return UserOut.of(
        user,
        mfa_enrolled=await mfa.is_enrolled(db, user.id),
        oidc_linked=linked,
        has_password=user.id in await accounts.with_password(db),
    )


async def _refused(
    db: Db,
    request: Request,
    actor: tuple[UUID, str],
    action: str,
    target: str | None,
    err: AccountError,
    **detail: object,
) -> None:
    """Audit a refused change in a transaction of its own: what the request did so far is
    rolled back, so its step-up code is not spent."""
    await db.rollback()
    await audit.record(
        db,
        action=action,
        outcome=Outcome.FAILURE,
        actor=actor[0],
        actor_name=actor[1],
        target=target,
        ip=client_ip(request),
        detail={"reason": err.code, **detail},
    )
    await db.commit()


@router.get("")
async def list_users(_user: CurrentUser, db: Db) -> list[UserOut]:
    enrolled, linked = await _enrolled_ids(db), await oidc.linked_users(db)
    users = await db.scalars(select(User).order_by(User.username_key))
    passwords = await accounts.with_password(db)
    return [
        UserOut.of(
            u,
            mfa_enrolled=u.id in enrolled,
            oidc_linked=u.id in linked,
            has_password=u.id in passwords,
        )
        for u in users
    ]


class UserIn(Input):
    username: Username
    password: Secret
    role: Role
    language: Language | None = None
    """Default: the installation language (setting ``language``)."""


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=ADMIN_STEP_UP)
async def create_user(
    body: UserIn, request: Request, admin: AdminUser, step_up: StepUpCode, db: Db
) -> UserOut:
    """New user; they enrol TOTP at their first login."""
    actor = (admin.id, admin.username)
    try:
        accounts.check_username(body.username)
        # Slow: before the transaction (no database statement has run since the step-up check).
        password_hash = await accounts.new_password_hash(body.password)
        language = body.language or Language(await settings_store.get(db, settings_store.LANGUAGE))
        user = await accounts.create_user(
            db,
            username=body.username,
            password_hash=password_hash,
            role=body.role,
            language=language,
        )
    except AccountError as err:
        named = {"username": body.username} if err.code == "username_taken" else {}
        await _refused(db, request, actor, "user.create", None, err, role=body.role.value, **named)
        raise
    await step_up.spend(db)
    await audit.record(
        db,
        action="user.create",
        actor=admin.id,
        actor_name=admin.username,
        target=f"user:{user.id}",
        ip=client_ip(request),
        detail={"username": user.username, "role": user.role},
    )
    await db.commit()
    return await _out(db, user)


class UserPatch(Input):
    role: Role | None = None
    disabled: bool | None = None


@router.patch("/{user_id}", dependencies=ADMIN_STEP_UP)
async def update_user(
    user_id: UUID,
    body: UserPatch,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
) -> UserOut:
    """Change role and/or disabled state. The last enabled admin cannot be demoted or disabled.
    Disabling a user closes their sessions. A request that changes nothing spends no code."""
    actor = (admin.id, admin.username)
    try:
        user, changes = await accounts.change_user(
            db, user_id, role=body.role, disabled=body.disabled
        )
    except AccountError as err:
        asked = body.model_dump(exclude_none=True, mode="json")
        await _refused(db, request, actor, "user.update", f"user:{user_id}", err, **asked)
        raise
    if not changes:
        return await _out(db, user)
    if user.disabled:
        await sessions.revoke_all(db, user.id, now=clock.utcnow())
    await step_up.spend(db)
    await audit.record(
        db,
        action="user.update",
        actor=admin.id,
        actor_name=admin.username,
        target=f"user:{user.id}",
        ip=client_ip(request),
        detail=changes,
    )
    await db.commit()
    return await _out(db, user)


@router.post("/{user_id}/reset-2fa", dependencies=ADMIN_STEP_UP)
async def reset_2fa(
    user_id: UUID, request: Request, admin: AdminUser, step_up: StepUpCode, db: Db
) -> UserOut:
    """Remove the user's TOTP and recovery codes and close their sessions; they enrol again at
    the next login."""
    actor = (admin.id, admin.username)
    user = await db.get(User, user_id)
    if user is None:
        err = AccountError("user not found", status=404, code="not_found")
        await _refused(db, request, actor, "user.reset_2fa", f"user:{user_id}", err)
        raise err
    await mfa.reset_mfa(db, user.id)
    await sessions.revoke_all(db, user.id, now=clock.utcnow())
    await step_up.spend(db)
    await audit.record(
        db,
        action="user.reset_2fa",
        actor=admin.id,
        actor_name=admin.username,
        target=f"user:{user.id}",
        ip=client_ip(request),
    )
    await db.commit()
    return await _out(db, user)
