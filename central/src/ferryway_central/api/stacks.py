"""Stacks (``/api/v1/stacks``), their components, definition reads and saved definitions. The
status of an operation (fast reads included) is read from :mod:`.operations` (stage 6).

Every role lists stacks and reads their components, flags and the database flag; observers
never see definition versions (every ``/definitions`` route needs the admin role). Changes
need the admin role; the clear view and the download of a definition also need a step-up code
and are audited with the stack and version only. Audit details never hold content, keys or
values.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from ferryway_central import audit, clock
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
from ferryway_central.db.models import (
    Component,
    ComponentKind,
    DefinitionVersion,
    Node,
    Stack,
    StackStatus,
    User,
)
from ferryway_central.definitions import bundle as bundles
from ferryway_central.definitions import views
from ferryway_central.definitions.masking import Masker
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.operations.dispatcher import Dispatcher, OperationRefusedError
from ferryway_central.runtime import Runtime
from ferryway_central.schedule import service as schedule_service
from ferryway_central.security.keys import KeySet
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["stacks"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]
ADMIN_STEP_UP = [Depends(require_admin), Depends(require_step_up)]


def dispatcher(runtime: RuntimeDep) -> Dispatcher:
    if runtime.ops is None:
        raise OperationRefusedError("operations are not available", code="unavailable", status=503)
    return runtime.ops


# --- output ----------------------------------------------------------------------------------


class ComponentOut(BaseModel):
    id: UUID
    kind: str
    key: str
    docker_id: str | None
    summary: dict[str, Any] | None
    present: bool
    included: bool
    """Effective choice: locked -> false; else the override; else true."""
    included_override: bool | None
    locked_reason: str | None
    choosable: bool
    """Volumes, binds and images that are not locked have an include/exclude choice."""
    first_seen_at: datetime
    last_seen_at: datetime

    @classmethod
    def of(cls, c: Component) -> "ComponentOut":
        return cls(
            id=c.id,
            kind=c.kind,
            key=c.key,
            docker_id=c.docker_id,
            summary=c.summary,
            present=c.present,
            included=c.included,
            included_override=c.included_override,
            locked_reason=c.locked_reason,
            choosable=c.kind in Component.CHOOSABLE and c.locked_reason is None,
            first_seen_at=c.first_seen_at,
            last_seen_at=c.last_seen_at,
        )


class StackOut(BaseModel):
    id: UUID
    node_id: UUID
    node_name: str | None
    key: str
    kind: str
    """``compose``, ``portainer`` or ``container`` (a standalone container)."""
    name: str
    status: str
    first_seen_at: datetime
    last_seen_at: datetime
    portainer_instance_id: UUID | None
    portainer_stack_id: int | None
    definition_source: str | None
    definition_drift: str | None
    definition_flags: dict[str, Any] | None
    definition_read_at: datetime | None
    has_database: bool
    has_database_detected: bool
    has_database_override: bool | None
    containers_running: int
    containers_total: int
    """One-off containers are not counted."""
    health: str
    """``unhealthy``, ``starting``, ``healthy`` (the worst of the containers with a health
    check), ``none`` (no health check) or ``unknown`` (no container)."""
    max_downtime_minutes: int
    health_timeout_minutes: int
    full_check: bool
    """Every file is read again while the stack is stopped."""

    @classmethod
    def of(cls, s: Stack, node_name: str | None, comps: list[Component]) -> "StackOut":
        containers = [
            c
            for c in comps
            if c.kind == ComponentKind.CONTAINER.value
            and c.present
            and not ((c.summary or {}).get("compose") or {}).get("oneoff")
        ]
        states = [(c.summary or {}).get("health", "") for c in containers]
        if not containers:
            health = "unknown"
        elif "unhealthy" in states:
            health = "unhealthy"
        elif "starting" in states:
            health = "starting"
        elif "healthy" in states:
            health = "healthy"
        else:
            health = "none"
        return cls(
            id=s.id,
            node_id=s.node_id,
            node_name=node_name,
            key=s.key,
            kind=s.kind,
            name=s.name,
            status=s.status,
            first_seen_at=s.first_seen_at,
            last_seen_at=s.last_seen_at,
            portainer_instance_id=s.portainer_instance_id,
            portainer_stack_id=s.portainer_stack_id,
            definition_source=s.definition_source,
            definition_drift=s.definition_drift,
            definition_flags=s.definition_flags,
            definition_read_at=s.definition_read_at,
            has_database=s.has_database,
            has_database_detected=s.has_database_detected,
            has_database_override=s.has_database_override,
            containers_running=sum(
                1 for c in containers if (c.summary or {}).get("state") == "running"
            ),
            containers_total=len(containers),
            health=health,
            max_downtime_minutes=s.max_downtime_minutes,
            health_timeout_minutes=s.health_timeout_minutes,
            full_check=s.full_check,
        )


class MigrationRefOut(BaseModel):
    id: UUID
    state: str


class StackDetailOut(StackOut):
    components: list[ComponentOut]
    migration: MigrationRefOut | None = None
    """The open migration of the stack (phase 2)."""


async def _components(db: Db, stack_ids: list[UUID]) -> dict[UUID, list[Component]]:
    out: dict[UUID, list[Component]] = {i: [] for i in stack_ids}
    if stack_ids:
        rows = await db.scalars(
            select(Component)
            .where(Component.stack_id.in_(stack_ids))
            .order_by(Component.kind, Component.key)
        )
        for c in rows:
            out[c.stack_id].append(c)
    return out


async def _stack(db: Db, stack_id: UUID) -> Stack:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise StackError("stack not found", status=404, code="not_found")
    return stack


async def _detail(db: Db, stack: Stack) -> StackDetailOut:
    node = await db.get(Node, stack.node_id)
    comps = (await _components(db, [stack.id]))[stack.id]
    base = StackOut.of(stack, node.name if node else None, comps)
    from ferryway_central.db.models_migration import FINAL_STATES, StackMigration

    mig = await db.scalar(
        select(StackMigration).where(
            StackMigration.stack_id == stack.id, StackMigration.state.notin_(FINAL_STATES)
        )
    )
    return StackDetailOut(
        **base.model_dump(),
        components=[ComponentOut.of(c) for c in comps],
        migration=MigrationRefOut(id=mig.id, state=mig.state) if mig is not None else None,
    )


async def _audit(
    db: Db, request: Request, user: User, action: str, target: str, **detail: Any
) -> None:
    await audit.record(
        db,
        action=action,
        actor=user.id,
        actor_name=user.username,
        target=target,
        ip=client_ip(request),
        detail=detail or None,
    )


# --- stacks ------------------------------------------------------------------------------------


@router.get("/stacks")
async def list_stacks(
    _user: CurrentUser,
    db: Db,
    node_id: UUID | None = None,
    stack_status: Annotated[StackStatus | None, Query(alias="status")] = None,
) -> list[StackOut]:
    query = (
        select(Stack, Node.name)
        .join(Node, Node.id == Stack.node_id)
        .where(Stack.deleted_at.is_(None), Node.deleted_at.is_(None))
        .order_by(Node.name, Stack.name, Stack.key)
    )
    if node_id is not None:
        query = query.where(Stack.node_id == node_id)
    if stack_status is not None:
        query = query.where(Stack.status == stack_status.value)
    rows = list((await db.execute(query)).all())
    comps = await _components(db, [s.id for s, _ in rows])
    return [StackOut.of(s, name, comps[s.id]) for s, name in rows]


@router.get("/stacks/{stack_id}")
async def get_stack(stack_id: UUID, _user: CurrentUser, db: Db) -> StackDetailOut:
    return await _detail(db, await _stack(db, stack_id))


class StackPatch(Input):
    has_database: bool | None
    """True or false overrides the detected value; null goes back to automatic."""


@router.patch("/stacks/{stack_id}")
async def update_stack(
    stack_id: UUID, body: StackPatch, request: Request, admin: AdminUser, db: Db
) -> StackDetailOut:
    stack = await _stack(db, stack_id)
    stack.has_database_override = body.has_database
    await _audit(
        db, request, admin, "stack.update", f"stack:{stack.id}", has_database=body.has_database
    )
    await db.commit()
    return await _detail(db, stack)


class ComponentPatch(Input):
    included: bool | None
    """True or false overrides the default (included); null goes back to the default."""


@router.patch("/stacks/{stack_id}/components/{component_id}")
async def update_component(
    stack_id: UUID,
    component_id: UUID,
    body: ComponentPatch,
    request: Request,
    admin: AdminUser,
    db: Db,
) -> ComponentOut:
    stack = await _stack(db, stack_id)
    comp = await db.get(Component, component_id)
    if comp is None or comp.stack_id != stack.id:
        raise StackError("component not found", status=404, code="not_found")
    if comp.locked_reason is not None:
        raise StackError(
            "this component is always excluded (system path, network volume or Ferryway)",
            code="component_locked",
        )
    if comp.kind not in Component.CHOOSABLE:
        raise StackError(
            "only volumes, bind folders and images can be included or excluded",
            code="component_not_choosable",
        )
    comp.included_override = body.included
    await _audit(
        db,
        request,
        admin,
        "stack.component.update",
        f"stack:{stack.id}",
        component=str(comp.id),
        kind=comp.kind,
        included=body.included,
    )
    await db.commit()
    return ComponentOut.of(comp)


class StackDeleteIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=255)]
    """The stack name, typed again."""


@router.delete("/stacks/{stack_id}")
async def delete_stack(
    stack_id: UUID, body: StackDeleteIn, request: Request, admin: AdminUser, db: Db
) -> dict[str, Any]:
    """Remove a missing stack from the catalogue (its rows stay for the history)."""
    stack = await _stack(db, stack_id)
    if stack.status != StackStatus.MISSING.value:
        raise StackError(
            "only stacks missing from their node can be removed", code="stack_not_missing"
        )
    if body.name != stack.name:
        raise StackError("type the stack name exactly to confirm", status=422, code="name_mismatch")
    stack.deleted_at = clock.utcnow()
    await schedule_service.stack_deleted(db, stack.id, stack.deleted_at)
    await _audit(db, request, admin, "stack.delete", f"stack:{stack.id}", name=stack.name)
    await db.commit()
    return {"id": str(stack.id), "name": stack.name}


# --- fast reads -------------------------------------------------------------------------------


class OperationStarted(BaseModel):
    operation_id: UUID


@router.post("/nodes/{node_id}/inventory", status_code=status.HTTP_202_ACCEPTED)
async def request_inventory(
    node_id: UUID,
    request: Request,
    admin: AdminUser,
    db: Db,
    ops: Annotated[Dispatcher, Depends(dispatcher)],
) -> OperationStarted:
    actor, name = admin.id, admin.username
    await db.commit()  # no transaction stays open while the operation is created
    op_id = await ops.request_inventory(node_id, str(actor))
    await audit.record(
        db,
        action="inventory.request",
        actor=actor,
        actor_name=name,
        target=f"node:{node_id}",
        ip=client_ip(request),
        detail={"operation": str(op_id)},
    )
    await db.commit()
    return OperationStarted(operation_id=op_id)


@router.post("/stacks/{stack_id}/definition/read", status_code=status.HTTP_202_ACCEPTED)
async def request_definition_read(
    stack_id: UUID,
    request: Request,
    admin: AdminUser,
    db: Db,
    ops: Annotated[Dispatcher, Depends(dispatcher)],
) -> OperationStarted:
    actor, name = admin.id, admin.username
    await _stack(db, stack_id)
    await db.commit()
    op_id, _created = await ops.request_definition_read(stack_id, str(actor))
    await audit.record(
        db,
        action="definition.read_request",
        actor=actor,
        actor_name=name,
        target=f"stack:{stack_id}",
        ip=client_ip(request),
        detail={"operation": str(op_id)},
    )
    await db.commit()
    return OperationStarted(operation_id=op_id)


# --- definitions (administrators only) -----------------------------------------------------


class VersionOut(BaseModel):
    version: int
    source: str
    drift: str | None
    size_bytes: int
    compose_version: str | None
    created_at: datetime


class PartOut(BaseModel):
    name: str
    role: str
    content: str


class DefinitionOut(BaseModel):
    version: int
    source: str
    masked: bool
    parts: list[PartOut]


class DiffPartOut(BaseModel):
    name: str
    diff: str


class DiffOut(BaseModel):
    version: int
    against: int
    parts: list[DiffPartOut]


async def _version(db: Db, stack_id: UUID, version: int) -> tuple[Stack, DefinitionVersion]:
    stack = await _stack(db, stack_id)
    row = await bundles.get_version(db, stack.id, version)
    if row is None:
        raise StackError("definition version not found", status=404, code="not_found")
    return stack, row


def _masker(keys: KeySet, stack: Stack) -> Masker:
    return Masker(keys.definition_hmac, str(stack.id))


@router.get("/stacks/{stack_id}/definitions", dependencies=[Depends(require_admin)])
async def list_definitions(stack_id: UUID, db: Db) -> list[VersionOut]:
    stack = await _stack(db, stack_id)
    rows = await db.scalars(
        select(DefinitionVersion)
        .where(DefinitionVersion.stack_id == stack.id)
        .order_by(DefinitionVersion.version.desc())
    )
    return [
        VersionOut(
            version=r.version,
            source=r.source,
            drift=r.drift,
            size_bytes=r.size_bytes,
            compose_version=r.compose_version,
            created_at=r.created_at,
        )
        for r in rows
    ]


Version = Annotated[int, Field(ge=1)]


@router.get("/stacks/{stack_id}/definitions/{version}", dependencies=[Depends(require_admin)])
async def view_definition(stack_id: UUID, version: Version, db: Db, keys: Keys) -> DefinitionOut:
    """Masked view (best effort: see :mod:`ferryway_central.definitions.masking`)."""
    stack, row = await _version(db, stack_id, version)
    parts = views.parts(bundles.decrypt(keys, row), _masker(keys, stack))
    return DefinitionOut(
        version=row.version,
        source=row.source,
        masked=True,
        parts=[PartOut(name=p.name, role=p.role, content=p.content) for p in parts],
    )


@router.get("/stacks/{stack_id}/definitions/{version}/diff", dependencies=[Depends(require_admin)])
async def diff_definition(
    stack_id: UUID, version: Version, against: Annotated[int, Query(ge=1)], db: Db, keys: Keys
) -> DiffOut:
    stack, row = await _version(db, stack_id, version)
    _, other = await _version(db, stack_id, against)
    masker = _masker(keys, stack)
    old = views.parts(bundles.decrypt(keys, other), masker)
    new = views.parts(bundles.decrypt(keys, row), masker)
    return DiffOut(
        version=row.version,
        against=other.version,
        parts=[
            DiffPartOut(**p) for p in views.diff(old, new, f"v{other.version}", f"v{row.version}")
        ],
    )


@router.post("/stacks/{stack_id}/definitions/{version}/reveal", dependencies=ADMIN_STEP_UP)
async def reveal_definition(
    stack_id: UUID,
    version: Version,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    keys: Keys,
) -> DefinitionOut:
    """The definition in clear (step-up, audited with stack and version only)."""
    stack, row = await _version(db, stack_id, version)
    parts = views.parts(bundles.decrypt(keys, row), None)
    await step_up.spend(db)
    await _audit(db, request, admin, "definition.reveal", f"stack:{stack.id}", version=version)
    await db.commit()
    return DefinitionOut(
        version=row.version,
        source=row.source,
        masked=False,
        parts=[PartOut(name=p.name, role=p.role, content=p.content) for p in parts],
    )


@router.post("/stacks/{stack_id}/definitions/{version}/download", dependencies=ADMIN_STEP_UP)
async def download_definition(
    stack_id: UUID,
    version: Version,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    keys: Keys,
) -> Response:
    """Zip of the files and the Docker description, in clear (step-up, audited)."""
    stack, row = await _version(db, stack_id, version)
    data = views.archive(bundles.decrypt(keys, row))
    await step_up.spend(db)
    await _audit(db, request, admin, "definition.download", f"stack:{stack.id}", version=version)
    await db.commit()
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in stack.name)[:64]
    return Response(
        data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe or "stack"}-v{version}.zip"'},
    )
