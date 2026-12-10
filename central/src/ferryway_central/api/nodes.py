"""Nodes (``/api/v1/nodes``). Every role reads; enrolment, revocation and removal need the
admin role and a step-up code. Revocation and removal also need the node name typed again.
Refused changes are audited (outcome ``failure``, ``reason`` = the error code).

The enrolment response is the only place where the enrolment token appears (also inside the
``command``); it is never stored, logged or audited.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field

from ferryway_central import audit, clock, settings_store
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
from ferryway_central.channel import protocol
from ferryway_central.db.models import Certificate, Node, NodeStatus, Outcome, User
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.nodes import commands, enrollment, management
from ferryway_central.nodes.errors import NodeError
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.runtime import Runtime
from ferryway_central.security import pki
from ferryway_central.security.keys import KeySet

router = APIRouter(prefix="/nodes", tags=["nodes"], dependencies=[Depends(require_ready)])

ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]
NodeName = Annotated[str, Field(min_length=1, max_length=64)]
MIN_DOCKER_MAJOR = 28
"""Oldest supported Docker Engine major version (specification, phase 1 versions: Docker
Engine 28 minimum, still to be confirmed by tests)."""


class CertificateOut(BaseModel):
    serial: str
    not_before: datetime
    not_after: datetime
    status: str


class NodeOut(BaseModel):
    id: UUID
    name: str
    status: NodeStatus
    connected: bool
    """A channel is open now."""
    reachable: bool
    """Channel open and last frame younger than 90 seconds."""
    last_seen_at: datetime | None
    agent_version: str | None
    protocol_version: int | None
    agent_outdated: bool
    """The agent speaks an older protocol version than the central's current one."""
    docker_version: str | None
    docker_api_version: str | None
    docker_engine_id: str | None
    architecture: str | None
    docker_outdated: bool
    """The node reports a Docker Engine older than the minimum supported version."""
    docker_reachable: bool | None
    docker_error: str | None
    clock_skew_ms: int | None
    clock_skew_warning: bool
    certificate: CertificateOut | None
    portainer_instance_id: UUID | None
    portainer_endpoint_id: int | None
    created_at: datetime
    revoked_at: datetime | None

    @classmethod
    def of(cls, node: Node, cert: Certificate | None, runtime: Runtime) -> "NodeOut":
        hub = runtime.channels
        now = clock.utcnow()
        conn = hub.get(node.id)
        last_seen = node.last_seen_at
        if conn is not None and (last_seen is None or conn.last_frame_at > last_seen):
            last_seen = conn.last_frame_at  # the database copy is written every few seconds
        skew_limit = protocol.CLOCK_SKEW_LIMIT.total_seconds() * 1000
        return cls(
            id=node.id,
            name=node.name,
            status=NodeStatus(node.status),
            connected=conn is not None,
            reachable=hub.reachable(node.id, now),
            last_seen_at=last_seen,
            agent_version=node.agent_version,
            protocol_version=node.protocol_version,
            agent_outdated=node.protocol_version is not None
            and node.protocol_version < protocol.CURRENT_PROTOCOL_VERSION,
            docker_version=node.docker_version,
            docker_api_version=node.docker_api_version,
            docker_engine_id=node.docker_engine_id,
            architecture=node.architecture,
            docker_outdated=docker_outdated(node.docker_version),
            docker_reachable=node.docker_reachable,
            docker_error=node.docker_error,
            clock_skew_ms=node.clock_skew_ms,
            clock_skew_warning=node.clock_skew_ms is not None
            and abs(node.clock_skew_ms) > skew_limit,
            certificate=CertificateOut(
                serial=cert.serial,
                not_before=cert.not_before,
                not_after=cert.not_after,
                status=cert.status,
            )
            if cert is not None
            else None,
            portainer_instance_id=node.portainer_instance_id,
            portainer_endpoint_id=node.portainer_endpoint_id,
            created_at=node.created_at,
            revoked_at=node.revoked_at,
        )


def docker_outdated(version: str | None) -> bool:
    """True when ``version`` (as reported by the engine, e.g. ``29.1.0``) has a major number
    below :data:`MIN_DOCKER_MAJOR`; unknown or unparsable versions are not flagged."""
    if not version:
        return False
    major, _, _ = version.strip().lstrip("vV").partition(".")
    return major.isdigit() and int(major) < MIN_DOCKER_MAJOR


async def _out(db: Db, node: Node, runtime: Runtime) -> NodeOut:
    certs = await management.active_certificates(db, [node.id])
    return NodeOut.of(node, certs.get(node.id), runtime)


async def _refused(
    db: Db,
    request: Request,
    admin: User,
    action: str,
    target: str | None,
    err: NodeError,
    **kw: object,
) -> None:
    """Audit a refused change in its own transaction (the step-up code is not spent)."""
    actor, actor_name = admin.id, admin.username  # read before the rollback expires them
    await db.rollback()
    await audit.record(
        db,
        action=action,
        outcome=Outcome.FAILURE,
        actor=actor,
        actor_name=actor_name,
        target=target,
        ip=client_ip(request),
        detail={"reason": err.code, **kw},
    )
    await db.commit()


@router.get("")
async def list_nodes(_user: CurrentUser, db: Db, runtime: RuntimeDep) -> list[NodeOut]:
    nodes = await management.live_nodes(db)
    certs = await management.active_certificates(db, [n.id for n in nodes])
    return [NodeOut.of(n, certs.get(n.id), runtime) for n in nodes]


class EnrollmentIn(Input):
    name: NodeName


class EnrollmentOut(BaseModel):
    """One-time response: ``token`` and ``command`` are never shown again."""

    name: str
    token: str
    expires_at: datetime
    command: str
    ca_fingerprint: str
    agent_url: str


@router.post("/enrollment", status_code=status.HTTP_201_CREATED, dependencies=ADMIN_STEP_UP)
async def create_enrollment(
    body: EnrollmentIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    keys: Keys,
) -> EnrollmentOut:
    """New one-time enrolment token (15 minutes) and the ``docker run`` command for the node."""
    now = clock.utcnow()
    try:
        ca = await pki.load_ca(db, keys.db_secrets)
        host = await settings_store.get(db, settings_store.AGENT_HOST)
        port = await settings_store.get(db, settings_store.AGENT_PORT)
        if ca is None or host is None or port is None:
            raise NodeError(
                "the agent address or the certificate authority is missing; finish the setup",
                status=409,
                code="not_configured",
            )
        image = await settings_store.get(db, settings_store.AGENT_IMAGE)
        new = await enrollment.create_token(db, name=body.name, created_by=admin.id, now=now)
    except NodeError as err:
        await _refused(db, request, admin, "node.enrollment_create", None, err, name=body.name)
        raise
    await step_up.spend(db)
    await audit.record(
        db,
        action="node.enrollment_create",
        actor=admin.id,
        actor_name=admin.username,
        target=f"enrollment:{new.row.id}",
        ip=client_ip(request),
        detail={
            "name": body.name,
            "expires_at": new.row.expires_at.isoformat(),
            **({"replaced_enrolments": new.replaced} if new.replaced else {}),
        },
    )
    await db.commit()
    url = commands.agent_url(host, port)
    fingerprint = ca.fingerprint
    return EnrollmentOut(
        name=body.name,
        token=new.token,
        expires_at=new.row.expires_at,
        command=commands.run_command(
            image=image, central_url=url, token=new.token, ca_fingerprint=fingerprint
        ),
        ca_fingerprint=fingerprint,
        agent_url=url,
    )


@router.get("/{node_id}")
async def get_node(node_id: UUID, _user: CurrentUser, db: Db, runtime: RuntimeDep) -> NodeOut:
    return await _out(db, await management.get_live(db, node_id), runtime)


class ConfirmIn(Input):
    name: NodeName
    """The node name, typed again."""


class RevokedOut(NodeOut):
    removal_command: str
    """Run on the node to remove the agent container and its state (it keeps retrying)."""


@router.post("/{node_id}/revoke", dependencies=ADMIN_STEP_UP)
async def revoke_node(
    node_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
) -> RevokedOut:
    """Revoke the node and its certificate and close its channel now. The response carries the
    command that removes the agent from the node."""
    now = clock.utcnow()
    target = f"node:{node_id}"
    try:
        node = await management.get_live(db, node_id)
        management.check_confirmation(node, body.name)
        await management.revoke(db, node, now)
    except NodeError as err:
        await _refused(db, request, admin, "node.revoke", target, err)
        raise
    await step_up.spend(db)
    await audit.record(
        db,
        action="node.revoke",
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail={"name": node.name},
    )
    await db.commit()
    await runtime.channels.close_node(
        node.id,
        pb.REFUSED_REASON_REVOKED,
        "this node was revoked; enrol it again to reconnect",
        protocol.CLOSE_REFUSED,
    )
    out = await _out(db, node, runtime)
    return RevokedOut(**out.model_dump(), removal_command=commands.removal_command())


class DeletedOut(BaseModel):
    id: UUID
    name: str
    removal_command: str
    """Run on the node to remove the agent container and its state."""


@router.delete("/{node_id}", dependencies=ADMIN_STEP_UP)
async def delete_node(
    node_id: UUID,
    body: ConfirmIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
) -> DeletedOut:
    """Remove a revoked node from the interface; its history is kept."""
    now = clock.utcnow()
    target = f"node:{node_id}"
    try:
        node = await management.get_live(db, node_id)
        management.check_confirmation(node, body.name)
        await management.soft_delete(db, node, now)
    except NodeError as err:
        await _refused(db, request, admin, "node.delete", target, err)
        raise
    await step_up.spend(db)
    await audit.record(
        db,
        action="node.delete",
        actor=admin.id,
        actor_name=admin.username,
        target=target,
        ip=client_ip(request),
        detail={"name": node.name},
    )
    await db.commit()
    return DeletedOut(id=node.id, name=node.name, removal_command=commands.removal_command())
