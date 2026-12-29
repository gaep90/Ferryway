"""Node settings (``/api/v1/settings/nodes``): lifetime of node certificates, the agent
image used in enrolment commands and updates, automatic agent updates. Every role reads;
changes need the admin role and a step-up code."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ferryway_central import audit, settings_store
from ferryway_central.api.schemas import Input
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

router = APIRouter(
    prefix="/settings/nodes", tags=["settings"], dependencies=[Depends(require_ready)]
)

Lifetime = Annotated[
    int,
    Field(ge=settings_store.CERT_LIFETIME_MIN_SECONDS, le=settings_store.CERT_LIFETIME_MAX_SECONDS),
]
Image = Annotated[
    str, Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
]


class NodeSettings(BaseModel):
    cert_lifetime_seconds: int
    """Lifetime of node certificates issued from now on; agents renew at two thirds."""
    agent_image: str
    agent_auto_update: bool
    """Agents older than the central update by themselves, one node at a time."""


class NodeSettingsPatch(Input):
    cert_lifetime_seconds: Lifetime | None = None
    agent_image: Image | None = None
    agent_auto_update: bool | None = None


async def _current(db: Db) -> NodeSettings:
    return NodeSettings(
        cert_lifetime_seconds=await settings_store.get(
            db, settings_store.NODE_CERT_LIFETIME_SECONDS
        ),
        agent_image=await settings_store.get(db, settings_store.AGENT_IMAGE),
        agent_auto_update=await settings_store.get(db, settings_store.AGENT_AUTO_UPDATE),
    )


@router.get("")
async def get_node_settings(_user: CurrentUser, db: Db) -> NodeSettings:
    return await _current(db)


@router.patch("", dependencies=[Depends(require_admin), Depends(require_step_up)])
async def update_node_settings(
    body: NodeSettingsPatch, request: Request, admin: AdminUser, step_up: StepUpCode, db: Db
) -> NodeSettings:
    changes = body.model_dump(exclude_none=True)
    if not changes:
        return await _current(db)
    if body.cert_lifetime_seconds is not None:
        await settings_store.set_value(
            db, settings_store.NODE_CERT_LIFETIME_SECONDS, body.cert_lifetime_seconds
        )
    if body.agent_image is not None:
        await settings_store.set_value(db, settings_store.AGENT_IMAGE, body.agent_image)
    if body.agent_auto_update is not None:
        await settings_store.set_value(db, settings_store.AGENT_AUTO_UPDATE, body.agent_auto_update)
    await step_up.spend(db)
    await audit.record(
        db,
        action="settings.nodes",
        actor=admin.id,
        actor_name=admin.username,
        ip=client_ip(request),
        detail=changes,
    )
    await db.commit()
    return await _current(db)
