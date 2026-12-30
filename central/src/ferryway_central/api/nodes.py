"""Nodes (``/api/v1/nodes``). Every role reads; enrolment, revocation and removal need the
admin role and a step-up code. Revocation and removal also need the node name typed again.
Refused changes are audited (outcome ``failure``, ``reason`` = the error code).

The enrolment response is the only place where the enrolment token appears (also inside the
``command``); it is never stored, logged or audited.
"""

from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select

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
from ferryway_central.db.models import (
    Certificate,
    Node,
    NodeInventory,
    NodeStatus,
    Outcome,
    User,
)
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.nodes import address, commands, enrollment, management
from ferryway_central.nodes.errors import NodeError
from ferryway_central.portainer import install
from ferryway_central.portainer.client import STATUS_UP, PortainerError
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.runtime import Runtime
from ferryway_central.security import pki
from ferryway_central.security.keys import KeySet
from ferryway_central.stacks.errors import StackError

router = APIRouter(prefix="/nodes", tags=["nodes"], dependencies=[Depends(require_ready)])

ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]
NodeName = Annotated[str, Field(min_length=1, max_length=64)]
INVENTORY_STALE_AFTER = timedelta(minutes=30)
MIN_DOCKER_MAJOR = 28
"""Oldest supported Docker Engine major version (specification, phase 1 versions: Docker
Engine 28 minimum, still to be confirmed by tests)."""


class CertificateOut(BaseModel):
    serial: str
    not_before: datetime
    not_after: datetime
    status: str


class AgentUpdateOut(BaseModel):
    state: str
    """``waiting``, ``updating``, ``failed`` or ``by_hand``."""
    reason: str | None
    retry_at: datetime | None
    """When a failed update is tried again by itself."""
    version: str
    """The central's version, the one the agent goes to."""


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
    agent_update: AgentUpdateOut | None = None
    """Set while the agent is older than the central."""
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
    portainer_match: str | None
    """``matched``, ``none`` or ``duplicate_engine_id`` (the engine ID is on two nodes or in
    two Portainer environments: no link is made)."""
    inventory_received_at: datetime | None
    inventory_stale: bool
    """No inventory yet, or the last one is older than 30 minutes."""
    remote: bool
    """It uses the public address."""
    upload_limit_mbit: int | None
    created_at: datetime
    revoked_at: datetime | None

    @classmethod
    def of(
        cls,
        node: Node,
        cert: Certificate | None,
        runtime: Runtime,
        inventory_at: datetime | None = None,
    ) -> "NodeOut":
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
            portainer_match=node.portainer_match,
            inventory_received_at=inventory_at,
            inventory_stale=node.status == NodeStatus.ACTIVE.value
            and (inventory_at is None or now - inventory_at > INVENTORY_STALE_AFTER),
            remote=bool(node.remote),
            upload_limit_mbit=node.upload_limit_mbit,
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


async def _inventory_times(db: Db, node_ids: list[UUID]) -> dict[UUID, datetime]:
    if not node_ids:
        return {}
    rows = await db.execute(
        select(NodeInventory.node_id, NodeInventory.received_at).where(
            NodeInventory.node_id.in_(node_ids)
        )
    )
    return {node_id: at for node_id, at in rows.all()}


async def _out(db: Db, node: Node, runtime: Runtime) -> NodeOut:
    certs = await management.active_certificates(db, [node.id])
    times = await _inventory_times(db, [node.id])
    out = NodeOut.of(node, certs.get(node.id), runtime, times.get(node.id))
    return (await _with_updates(db, runtime, [node], [out]))[0]


async def _with_updates(
    db: Db, runtime: Runtime, nodes: list[Node], outs: list[NodeOut]
) -> list[NodeOut]:
    service = runtime.agent_updates
    states = await service.states(db, nodes) if service is not None else {}
    for out in outs:
        found = states.get(out.id)
        if service is not None and found is not None:
            out.agent_update = AgentUpdateOut(
                state=found.state,
                reason=found.reason,
                retry_at=found.retry_at,
                version=service.version,
            )
    return outs


async def _refused(
    db: Db,
    request: Request,
    admin: User,
    action: str,
    target: str | None,
    err: NodeError | PortainerError,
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
    times = await _inventory_times(db, [n.id for n in nodes])
    outs = [NodeOut.of(n, certs.get(n.id), runtime, times.get(n.id)) for n in nodes]
    return await _with_updates(db, runtime, nodes, outs)


class EnrollmentIn(Input):
    name: NodeName
    remote: bool = False
    """Outside the network: the agent uses the public address."""


class EnrollmentOut(BaseModel):
    """One-time response: ``token`` and ``command`` are never shown again."""

    name: str
    token: str
    expires_at: datetime
    command: str
    ca_fingerprint: str
    agent_url: str


@router.post(
    "/enrollment",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def create_enrollment(
    body: EnrollmentIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
) -> EnrollmentOut:
    """New one-time enrolment token (15 minutes) and the ``docker run`` command for the node."""
    now = clock.utcnow()
    try:
        ca = await pki.load_ca(db, keys.db_secrets)
        reach = await address.of_agents(db, remote=body.remote)
        if reach is None and body.remote:
            raise NodeError(
                "set the public address first", status=409, code="public_address_missing"
            )
        if ca is None or reach is None:
            raise NodeError(
                "the agent address or the certificate authority is missing; finish the setup",
                status=409,
                code="not_configured",
            )
        image = await settings_store.get(db, settings_store.AGENT_IMAGE)
        new = await enrollment.create_token(
            db, name=body.name, created_by=admin.id, now=now, remote=body.remote
        )
    except NodeError as err:
        await _refused(db, request, admin, "node.enrollment_create", None, err, name=body.name)
        raise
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
    url = commands.agent_url(*reach)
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


class NodeDetailOut(NodeOut):
    unattached_volumes: list[str]
    """Volumes with a Compose project label whose project has no container."""
    unattached_networks: list[str]
    excluded_ferryway_containers: int
    inventory_warnings: list[str]


@router.get("/{node_id}")
async def get_node(node_id: UUID, _user: CurrentUser, db: Db, runtime: RuntimeDep) -> NodeDetailOut:
    node = await management.get_live(db, node_id)
    out = await _out(db, node, runtime)
    inv = await db.scalar(select(NodeInventory).where(NodeInventory.node_id == node.id))
    content: dict[str, Any] = inv.content if inv is not None else {}
    unattached = content.get("unattached") or {}
    return NodeDetailOut(
        **out.model_dump(),
        unattached_volumes=list(unattached.get("volumes") or []),
        unattached_networks=list(unattached.get("networks") or []),
        excluded_ferryway_containers=inv.excluded_ferryway_containers if inv else 0,
        inventory_warnings=[str(w) for w in content.get("warnings") or []][:50],
    )


class UploadLimitIn(Input):
    megabits: Annotated[int, Field(ge=1, le=100_000)] | None
    """Megabits per second; null: no limit."""


@router.put("/{node_id}/upload-limit", dependencies=[Depends(require_admin)])
async def set_upload_limit(
    node_id: UUID,
    body: UploadLimitIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    runtime: RuntimeDep,
) -> NodeOut:
    """The most the node's backups send, from the next one on."""
    node = await management.get_live(db, node_id)
    node.upload_limit_mbit = body.megabits
    await audit.record(
        db,
        action="node.upload_limit",
        actor=admin.id,
        actor_name=admin.username,
        target=f"node:{node_id}",
        ip=client_ip(request),
        detail={"name": node.name, "megabits": body.megabits},
    )
    await db.commit()
    return await _out(db, node, runtime)


class ConfirmIn(Input):
    name: NodeName
    """The node name, typed again."""


class RevokedOut(NodeOut):
    removal_command: str
    """Run on the node to remove the agent container and its state (it keeps retrying)."""


class AgentUpdateStarted(BaseModel):
    operation_id: UUID


@router.post(
    "/{node_id}/update-agent",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_admin)],
)
async def update_agent(
    node_id: UUID, request: Request, admin: AdminUser, db: Db, runtime: RuntimeDep
) -> AgentUpdateStarted:
    """Update the agent now, also after a failure. No code: the image is the one of the node
    settings, which need it."""
    node = await management.get_live(db, node_id)
    service = runtime.agent_updates
    if service is None:
        raise StackError("operations are not available", code="unavailable", status=503)
    async with service.starting:
        op = await service.request(db, node, admin.id)
        op_id = op.id
        await audit.record(
            db,
            action="node.update_agent",
            actor=admin.id,
            actor_name=admin.username,
            target=node.name,
            ip=client_ip(request),
            detail={"version": service.version},
        )
        await db.commit()
    service.kick_child(op_id)
    return AgentUpdateStarted(operation_id=op_id)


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
    portainer_removed: bool | None = None
    """With ``remove_through_portainer``: whether Portainer removed the agent container and
    its state volume (None when not asked)."""
    portainer_error: str | None = None
    agent_in_use: bool = False
    """Another active node runs on the same engine (or Portainer environment): its agent uses
    the same container and volume names, so nothing must be removed there."""


class DeleteIn(ConfirmIn):
    remove_through_portainer: bool = False
    """Also remove the agent container and its state volume through Portainer (nodes linked to
    a Portainer environment)."""


@router.delete("/{node_id}", dependencies=ADMIN_STEP_UP)
async def delete_node(
    node_id: UUID,
    body: DeleteIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    runtime: RuntimeDep,
) -> DeletedOut:
    """Remove a revoked node from the interface; its history is kept. With
    ``remove_through_portainer`` the agent container is removed through Portainer too."""
    now = clock.utcnow()
    target = f"node:{node_id}"
    try:
        node = await management.get_live(db, node_id)
        management.check_confirmation(node, body.name)
        if body.remove_through_portainer and (
            node.portainer_instance_id is None or node.portainer_endpoint_id is None
        ):
            raise NodeError(
                "the node is not linked to a Portainer environment",
                status=409,
                code="not_portainer",
            )
        await management.soft_delete(db, node, now)
    except NodeError as err:
        await _refused(db, request, admin, "node.delete", target, err)
        raise
    link = (node.portainer_instance_id, node.portainer_endpoint_id)
    actor, actor_name = admin.id, admin.username
    await step_up.spend(db)
    await audit.record(
        db,
        action="node.delete",
        actor=actor,
        actor_name=actor_name,
        target=target,
        ip=client_ip(request),
        detail={"name": node.name},
    )
    await db.commit()
    out = DeletedOut(id=node.id, name=node.name, removal_command=commands.removal_command())
    # The container and volume have fixed names: never remove them while another active node
    # runs on the same engine or environment (the host was enrolled again).
    conditions = []
    if link[0] is not None and link[1] is not None:
        conditions.append(
            and_(Node.portainer_instance_id == link[0], Node.portainer_endpoint_id == link[1])
        )
    if node.docker_engine_id:
        conditions.append(Node.docker_engine_id == node.docker_engine_id)
    other = (
        await db.scalar(
            select(Node.id)
            .where(
                Node.id != node.id,
                Node.deleted_at.is_(None),
                Node.status == NodeStatus.ACTIVE.value,
                or_(*conditions),
            )
            .limit(1)
        )
        if conditions
        else None
    )
    out.agent_in_use = other is not None
    await db.commit()  # no transaction open while Portainer is called
    if body.remove_through_portainer and link[0] is not None and link[1] is not None:
        error: PortainerError | None = None
        try:
            if other is not None:
                raise PortainerError(
                    "another node runs on this engine now; remove the old agent by hand",
                    code="agent_in_use",
                    status=409,
                )
            if runtime.portainer is None:
                raise PortainerError("Portainer is not available", code="unavailable")
            access = await runtime.portainer.access(link[0])
            async with runtime.portainer.client(access) as client:
                await install.remove_agent(client, link[1])
        except PortainerError as err:
            error = err
        await audit.record(
            db,
            action="node.agent_remove_portainer",
            outcome=Outcome.FAILURE if error else Outcome.SUCCESS,
            actor=actor,
            actor_name=actor_name,
            target=target,
            ip=client_ip(request),
            detail={"name": out.name, **({"reason": error.code} if error else {})},
        )
        await db.commit()
        out.portainer_removed = error is None
        out.portainer_error = error.code if error else None
    return out


# --- agent installation through Portainer -------------------------------------------------


class PortainerEnrollmentIn(Input):
    name: NodeName
    instance_id: UUID
    endpoint_id: Annotated[int, Field(ge=1)]
    remote: bool = False


class PendingNode(BaseModel):
    name: str
    instance_id: UUID
    endpoint_id: int
    container_id: str


class PortainerEnrollmentOut(BaseModel):
    """No secret: the enrolment token stays in the agent container's environment."""

    node_pending: PendingNode
    expires_at: datetime


@router.post(
    "/enrollment/portainer",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
async def enroll_through_portainer(
    body: PortainerEnrollmentIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> PortainerEnrollmentOut:
    """Install the agent in a Portainer environment: a one-time enrolment token (never
    returned), then pull, create and start the agent container through Portainer. Refused
    when the environment's engine is already an active node."""
    action = "node.enroll_portainer"
    actor, actor_name = admin.id, admin.username
    sync = runtime.portainer
    try:
        enrollment.check_name(body.name)
        if sync is None:
            raise PortainerError("Portainer support is not available", code="unavailable")
        await db.commit()
        access = await sync.access(body.instance_id)
        async with sync.client(access) as client:
            envs = {env.id: env for env in await client.environments()}
            env = envs.get(body.endpoint_id)
            if env is None:
                raise PortainerError("environment not found", code="not_found", status=404)
            if not env.supported:
                raise PortainerError(
                    "only Docker environments (socket, API or Portainer Agent) are supported",
                    code="environment_unsupported",
                    status=422,
                )
            if env.status != STATUS_UP:
                raise PortainerError("the environment is down", code="environment_down", status=409)
            engine = await client.engine_id(env.id)
        if engine:
            taken = await db.scalar(
                select(Node.id).where(
                    Node.docker_engine_id == engine,
                    Node.deleted_at.is_(None),
                    Node.status == NodeStatus.ACTIVE.value,
                )
            )
            if taken is not None:
                raise NodeError(
                    "this environment's Docker engine is already a node", code="engine_in_use"
                )
        ca = await pki.load_ca(db, keys.db_secrets)
        reach = await address.of_agents(db, remote=body.remote)
        if reach is None and body.remote:
            raise NodeError(
                "set the public address first", status=409, code="public_address_missing"
            )
        if ca is None or reach is None:
            raise NodeError(
                "the agent address or the certificate authority is missing; finish the setup",
                status=409,
                code="not_configured",
            )
        image = await settings_store.get(db, settings_store.AGENT_IMAGE)
        new = await enrollment.create_token(
            db, name=body.name, created_by=actor, now=clock.utcnow(), remote=body.remote
        )
    except (NodeError, PortainerError) as err:
        await _refused(db, request, admin, action, None, err, name=body.name)
        raise
    new.row.portainer_instance_id = body.instance_id
    new.row.portainer_endpoint_id = body.endpoint_id
    await audit.record(
        db,
        action=action,
        actor=actor,
        actor_name=actor_name,
        target=f"enrollment:{new.row.id}",
        ip=client_ip(request),
        detail={
            "name": body.name,
            "instance": str(body.instance_id),
            "environment": body.endpoint_id,
            "expires_at": new.row.expires_at.isoformat(),
        },
    )
    await db.commit()
    token_id, expires_at = new.row.id, new.row.expires_at
    spec = commands.agent_spec(
        image=image,
        central_url=commands.agent_url(*reach),
        token=new.token,
        ca_fingerprint=ca.fingerprint,
    )
    try:
        # Not during a backup of the instance's configuration.
        async with sync.write_lock(body.instance_id), sync.client(access) as client:
            container_id = await install.install_agent(client, body.endpoint_id, spec)
    except PortainerError as err:
        await enrollment.expire_token(db, token_id, clock.utcnow())
        await audit.record(
            db,
            action=action,
            outcome=Outcome.FAILURE,
            actor=actor,
            actor_name=actor_name,
            target=f"enrollment:{token_id}",
            ip=client_ip(request),
            detail={"name": body.name, "reason": err.code},
        )
        await db.commit()
        raise
    return PortainerEnrollmentOut(
        node_pending=PendingNode(
            name=body.name,
            instance_id=body.instance_id,
            endpoint_id=body.endpoint_id,
            container_id=container_id[:64],
        ),
        expires_at=expires_at,
    )
