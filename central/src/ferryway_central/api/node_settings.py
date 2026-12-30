"""Node settings (``/api/v1/settings/nodes``): lifetime of node certificates, the agent
image used in enrolment commands and updates, automatic agent updates. Every role reads;
changes need the admin role."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ferryway_central import agent_endpoint, audit, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    client_ip,
    require_admin,
    require_ready,
    require_step_up,
)
from ferryway_central.clock import utcnow
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.nodes import address
from ferryway_central.nodes.errors import NodeError
from ferryway_central.runtime import Runtime
from ferryway_central.security import pki
from ferryway_central.security.keys import KeySet
from ferryway_central.setup.wizard import check_host

RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]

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
    public_host: str | None
    """The address of the nodes outside the network; null while there is none."""
    public_port: int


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
        public_host=await settings_store.get(db, settings_store.AGENT_PUBLIC_HOST),
        public_port=await settings_store.get(db, settings_store.AGENT_PUBLIC_PORT),
    )


@router.get("")
async def get_node_settings(_user: CurrentUser, db: Db) -> NodeSettings:
    return await _current(db)


@router.patch("", dependencies=[Depends(require_admin)])
async def update_node_settings(
    body: NodeSettingsPatch, request: Request, admin: AdminUser, db: Db, keys: Keys
) -> NodeSettings:
    """No code for the settings, except another agent image: every node installs it by itself
    and gives it the Docker socket."""
    changes = body.model_dump(exclude_none=True)
    if not changes:
        return await _current(db)
    actor, actor_name = admin.id, admin.username
    if body.agent_image is not None:
        now = await settings_store.get(db, settings_store.AGENT_IMAGE)
        if body.agent_image != now:
            step_up = await require_step_up(request, db, admin, keys)
            await step_up.spend(db)
    if body.cert_lifetime_seconds is not None:
        await settings_store.set_value(
            db, settings_store.NODE_CERT_LIFETIME_SECONDS, body.cert_lifetime_seconds
        )
    if body.agent_image is not None:
        await settings_store.set_value(db, settings_store.AGENT_IMAGE, body.agent_image)
    if body.agent_auto_update is not None:
        await settings_store.set_value(db, settings_store.AGENT_AUTO_UPDATE, body.agent_auto_update)
    await audit.record(
        db,
        action="settings.nodes",
        actor=actor,
        actor_name=actor_name,
        ip=client_ip(request),
        detail=changes,
    )
    await db.commit()
    return await _current(db)


class PublicAddressIn(Input):
    host: Annotated[str, Field(min_length=1, max_length=253)]
    port: Annotated[int, Field(ge=1, le=65535)] = 443


class PublicAddressOut(BaseModel):
    host: str
    port: int
    check: str
    """``ok``, ``name_not_found``, ``unreachable`` or ``other_certificate``."""


@router.put("/public-address", dependencies=[Depends(require_admin)])
async def set_public_address(
    body: PublicAddressIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> PublicAddressOut:
    """Save the address for the nodes outside the network, add it to the certificate of the
    agent port and tell who answers there. Asked again, it only checks. Refused while nodes use
    another one: their agents keep the address they were enrolled with."""
    host = check_host(body.host)
    ca = await pki.load_ca(db, keys.db_secrets)
    if ca is None:
        raise NodeError("finish the setup first", status=409, code="not_configured")
    before = await address.of_agents(db, remote=True)
    if before != (host, body.port):
        if before is not None and await address.remote_nodes(db, utcnow()):
            raise NodeError(
                "nodes already use the public address", status=409, code="public_address_in_use"
            )
        await settings_store.set_value(db, settings_store.AGENT_PUBLIC_HOST, host)
        await settings_store.set_value(db, settings_store.AGENT_PUBLIC_PORT, body.port)
        await audit.record(
            db,
            action="settings.public_address",
            actor=admin.id,
            actor_name=admin.username,
            ip=client_ip(request),
            detail={"host": host, "port": body.port},
        )
        await db.commit()
        await agent_endpoint.refresh(runtime)
    await db.rollback()  # nothing is held while the network answers
    return PublicAddressOut(
        host=host, port=body.port, check=await address.check(host, body.port, ca)
    )
