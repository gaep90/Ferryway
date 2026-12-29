"""API tokens (``/api/v1/api-tokens``), administrators only. Creating and revoking need a step-up
code; the token itself is in the answer of the creation and nowhere else."""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, StringConstraints
from sqlalchemy import select

from ferryway_central import audit, clock
from ferryway_central.api.schemas import Input
from ferryway_central.auth import api_tokens
from ferryway_central.auth.deps import (
    AdminUser,
    Db,
    StepUpCode,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.db.models import ApiToken, User

router = APIRouter(prefix="/api-tokens", tags=["api-tokens"], dependencies=[Depends(require_ready)])

ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]


class ApiTokenOut(BaseModel):
    id: UUID
    name: str
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    state: Literal["active", "expired", "revoked", "user_disabled"]


class ApiTokenCreated(ApiTokenOut):
    token: str
    """Shown once."""


class ApiTokenIn(Input):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    expires_in_days: Literal[30, 90, 365] | None = 90
    """null: never expires."""


def _out(row: ApiToken, user: User) -> ApiTokenOut:
    state: Literal["active", "expired", "revoked", "user_disabled"] = "active"
    if row.revoked_at is not None:
        state = "revoked"
    elif row.expires_at is not None and clock.utcnow() >= row.expires_at:
        state = "expired"
    elif user.disabled:
        state = "user_disabled"
    return ApiTokenOut(
        id=row.id,
        name=row.name,
        created_by=user.username,
        created_at=row.created_at,
        expires_at=row.expires_at,
        last_used_at=row.last_used_at,
        state=state,
    )


@router.get("")
async def list_tokens(_admin: AdminUser, db: Db) -> list[ApiTokenOut]:
    rows = await db.execute(
        select(ApiToken, User)
        .join(User, User.id == ApiToken.user_id)
        .order_by(ApiToken.created_at.desc(), ApiToken.id)
    )
    return [_out(token, user) for token, user in rows]


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=ADMIN_STEP_UP)
async def create_token(
    body: ApiTokenIn, request: Request, admin: AdminUser, step_up: StepUpCode, db: Db
) -> ApiTokenCreated:
    now = clock.utcnow()
    days = body.expires_in_days
    row, token = await api_tokens.create(
        db,
        admin.id,
        name=body.name,
        expires_at=now + timedelta(days=days) if days else None,
        now=now,
    )
    await step_up.spend(db)
    await audit.record(
        db,
        action="api_token.create",
        actor=admin.id,
        actor_name=admin.username,
        target=f"api_token:{row.id}",
        ip=client_ip(request),
        detail={"name": row.name, "expires_in_days": days},
    )
    await db.commit()
    return ApiTokenCreated(**_out(row, admin).model_dump(), token=token)


@router.post("/{token_id}/revoke", dependencies=ADMIN_STEP_UP)
async def revoke_token(
    token_id: UUID, request: Request, admin: AdminUser, step_up: StepUpCode, db: Db
) -> ApiTokenOut:
    """Revoking twice changes nothing and spends no code."""
    row = await db.get(ApiToken, token_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API token not found")
    user = await db.get_one(User, row.user_id)
    if row.revoked_at is None:
        row.revoked_at = clock.utcnow()
        await step_up.spend(db)
        await audit.record(
            db,
            action="api_token.revoke",
            actor=admin.id,
            actor_name=admin.username,
            target=f"api_token:{row.id}",
            ip=client_ip(request),
            detail={"name": row.name},
        )
        await db.commit()
    return _out(row, user)
