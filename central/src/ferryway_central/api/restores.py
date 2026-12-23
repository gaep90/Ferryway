"""Restores (``/api/v1/restores``, stage 10): plans, checks, start, progress, cancel and the
actions after a failure; the claims of a stack (``/api/v1/stacks/{id}/claims``).

Every role reads restores and claims (safe fields only: names, paths, counts, codes); every
action needs the admin role. Modes 1 and 3 also need the typed stack name and a step-up code
(spent, and ``restore.start`` audited, in the transaction that creates the parent: a start
refused for any reason spends nothing). "Start the stack as it is" also needs both; "Forget" a
remnant needs the typed name. Errors carry a message key and safe parameters.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import (
    AdminUser,
    CurrentUser,
    Db,
    StepUp,
    client_ip,
    require_ready,
    require_step_up,
)
from ferryway_central.db.models import (
    Node,
    NodeStatus,
    Operation,
    PortainerMatch,
    Stack,
)
from ferryway_central.db.models_operations import BackupCopy, OperationStep
from ferryway_central.db.models_restore import (
    Restore,
    RestoreMode,
    StackKeyClaim,
    StackNodeHistory,
)
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.portainer import updates
from ferryway_central.restores.service import RestoreRefusedError, RestoreService
from ferryway_central.runtime import Runtime
from ferryway_central.security.keys import KeySet
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["restores"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


def restores(runtime: RuntimeDep) -> RestoreService:
    if runtime.restores is None:
        raise StackError("restores are not available", code="unavailable", status=503)
    return runtime.restores


Restores = Annotated[RestoreService, Depends(restores)]


async def _restore(db: AsyncSession, restore_id: UUID) -> Restore:
    r = await db.get(Restore, restore_id)
    if r is None:
        raise RestoreRefusedError("restore not found", code="not_found", status=404)
    return r


# --- views ------------------------------------------------------------------------------


class ChildOut(BaseModel):
    id: UUID
    type: str
    state: str
    node_id: UUID
    failure_reason: str | None
    progress: dict[str, Any] | None


class StepOut(BaseModel):
    name: str
    state: str
    started_at: datetime | None
    finished_at: datetime | None
    message: str | None


class RestoreOut(BaseModel):
    id: UUID
    state: str
    """Plan state: draft, checking, ready, started, discarded."""
    run_state: str | None
    """The parent's state once started (waiting is shown for pending)."""
    mode: str
    stack_id: UUID
    stack_name: str | None
    copy_id: UUID | None
    copy_time: datetime | None
    source_node_id: UUID | None
    target_node_id: UUID
    target_node_name: str | None
    operation_id: UUID | None
    created_at: datetime
    items: list[dict[str, Any]]
    recreate_route: str | None
    route_reason: str | None
    updates: dict[str, Any] | None
    """Portainer's Git updates of the old stack: ``{state, kinds}``, None without any."""
    skip_safety_copy: bool
    checks: list[dict[str, Any]]
    checks_pending: bool
    checked_at: datetime | None
    step: str | None
    phase: str | None
    origin_action: str | None
    data_written: bool
    safety_copy_id: UUID | None
    switched_at: datetime | None
    downtime_ms: int | None
    failure_reason: str | None
    result: dict[str, Any]
    steps: list[StepOut]
    children: list[ChildOut]


_RESULT_KEYS = (
    "items",
    "health",
    "healthy",
    "first_failure",
    "origin_not_healthy",
    "stop_unknown",
    "hold_lost",
    "created_objects",
    "recreate_failure",
    "portainer_error",
    "portainer_create_sent",
    "undo_of",
)


async def _out(db: AsyncSession, r: Restore, service: RestoreService | None) -> RestoreOut:
    stack = await db.get(Stack, r.stack_id)
    copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
    node = await db.get(Node, r.target_node_id)
    parent = await db.get(Operation, r.operation_id) if r.operation_id else None
    steps: list[StepOut] = []
    children: list[ChildOut] = []
    if parent is not None:
        steps = [
            StepOut(
                name=s.name,
                state=s.state,
                started_at=s.started_at,
                finished_at=s.finished_at,
                message=s.message,
            )
            for s in await db.scalars(
                select(OperationStep)
                .where(OperationStep.operation_id == parent.id)
                .order_by(OperationStep.position)
            )
        ]
    for op in await db.scalars(
        select(Operation)
        .where(Operation.restore_id == r.id, Operation.id != r.operation_id)
        .order_by(Operation.created_at)
    ):
        children.append(
            ChildOut(
                id=op.id,
                type=op.type,
                state="waiting" if op.status == "pending" else op.status,
                node_id=op.node_id,
                failure_reason=op.failure_reason,
                progress=service.progress.get(op.id) if service else None,
            )
        )
    run_state = None
    if parent is not None:
        run_state = "waiting" if parent.status == "pending" else parent.status
    pre = r.preflight or {}
    return RestoreOut(
        id=r.id,
        state=r.state,
        run_state=run_state,
        mode=r.mode,
        stack_id=r.stack_id,
        stack_name=stack.name if stack else None,
        copy_id=r.copy_id,
        copy_time=(copy.snapshot_time or copy.created_at) if copy else None,
        source_node_id=r.source_node_id,
        target_node_id=r.target_node_id,
        target_node_name=node.name if node else None,
        operation_id=r.operation_id,
        created_at=r.created_at,
        items=[{k: v for k, v in it.items()} for it in r.items],
        recreate_route=r.recreate_route,
        route_reason=r.route_reason,
        updates=updates.view(r),
        skip_safety_copy=r.skip_safety_copy,
        checks=list(pre.get("checks") or []),
        checks_pending=bool(pre.get("pending")),
        checked_at=r.preflight_at,
        step=r.step,
        phase=r.phase,
        origin_action=r.origin_action,
        data_written=r.data_written,
        safety_copy_id=r.safety_copy_id,
        switched_at=r.switched_at,
        downtime_ms=r.downtime_ms,
        failure_reason=r.failure_reason,
        result={k: v for k, v in (r.result or {}).items() if k in _RESULT_KEYS},
        steps=steps,
        children=children,
    )


class RestoreListItem(BaseModel):
    id: UUID
    state: str
    run_state: str | None
    mode: str
    stack_id: UUID
    stack_name: str | None
    copy_time: datetime | None
    target_node_name: str | None
    failure_reason: str | None
    created_at: datetime


@router.get("/restores")
async def list_restores(
    _user: CurrentUser,
    db: Db,
    stack_id: UUID | None = None,
    state: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RestoreListItem]:
    stmt = select(Restore).order_by(Restore.created_at.desc()).limit(limit)
    if stack_id is not None:
        stmt = stmt.where(Restore.stack_id == stack_id)
    if state is not None:
        stmt = stmt.where(Restore.state == state)
    out = []
    for r in await db.scalars(stmt):
        stack = await db.get(Stack, r.stack_id)
        copy = await db.get(BackupCopy, r.copy_id) if r.copy_id else None
        node = await db.get(Node, r.target_node_id)
        parent = await db.get(Operation, r.operation_id) if r.operation_id else None
        out.append(
            RestoreListItem(
                id=r.id,
                state=r.state,
                run_state=None
                if parent is None
                else ("waiting" if parent.status == "pending" else parent.status),
                mode=r.mode,
                stack_id=r.stack_id,
                stack_name=stack.name if stack else None,
                copy_time=(copy.snapshot_time or copy.created_at) if copy else None,
                target_node_name=node.name if node else None,
                failure_reason=r.failure_reason,
                created_at=r.created_at,
            )
        )
    return out


class TargetOut(BaseModel):
    node_id: UUID
    name: str
    connected: bool
    active: bool
    eligible: bool
    reason: str | None
    portainer: bool
    architecture: str | None
    agent_version: str | None
    is_stack_node: bool


@router.get("/restores/targets")
async def restore_targets(
    _admin: AdminUser, db: Db, runtime: RuntimeDep, stack_id: UUID, mode: str
) -> list[TargetOut]:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise RestoreRefusedError("stack not found", code="not_found", status=404)
    out = []
    for node in await db.scalars(select(Node).where(Node.deleted_at.is_(None)).order_by(Node.name)):
        connected = runtime.channels.get(node.id) is not None
        active = node.status == NodeStatus.ACTIVE.value
        own = node.id == stack.node_id
        reason = None
        if not active:
            reason = "node_revoked"
        elif not connected:
            reason = "node_not_connected"
        elif mode == RestoreMode.FULL_STACK.value and own:
            reason = "same_node"
        elif mode == RestoreMode.IN_PLACE.value and not own:
            reason = "not_stack_node"
        out.append(
            TargetOut(
                node_id=node.id,
                name=node.name,
                connected=connected,
                active=active,
                eligible=reason is None,
                reason=reason,
                portainer=node.portainer_match == PortainerMatch.MATCHED.value,
                architecture=node.architecture,
                agent_version=node.agent_version,
                is_stack_node=own,
            )
        )
    return out


@router.get("/restores/{restore_id}")
async def get_restore(
    restore_id: UUID, _user: CurrentUser, db: Db, runtime: RuntimeDep
) -> RestoreOut:
    return await _out(db, await _restore(db, restore_id), runtime.restores)


# --- plan ----------------------------------------------------------------------------------


class ItemIn(Input):
    kind: Annotated[str, Field(max_length=32)]
    source: Annotated[str, Field(max_length=1024)]
    target: Annotated[str | None, Field(max_length=128)] = None
    selected: bool | None = None
    create: bool | None = None


class PlanIn(Input):
    stack_id: UUID
    copy_id: UUID
    mode: Annotated[str, Field(max_length=16)]
    target_node_id: UUID | None = None
    items: Annotated[list[ItemIn] | None, Field(max_length=200)] = None
    route: Annotated[str | None, Field(max_length=32)] = None


class PlanCreated(BaseModel):
    restore_id: UUID


def _items(items: list[ItemIn] | None) -> list[dict[str, Any]] | None:
    if items is None:
        return None
    return [i.model_dump(exclude_none=True) for i in items]


@router.post("/restores", status_code=status.HTTP_201_CREATED)
async def create_restore(
    body: PlanIn, request: Request, admin: AdminUser, db: Db, service: Restores
) -> PlanCreated:
    await db.commit()
    rid = await service.create_plan(
        stack_id=body.stack_id,
        copy_id=body.copy_id,
        mode=body.mode,
        target_node_id=body.target_node_id,
        requested_by=str(admin.id),
        items=_items(body.items),
        route=body.route,
    )
    return PlanCreated(restore_id=rid)


class PlanPatch(Input):
    items: Annotated[list[ItemIn] | None, Field(max_length=200)] = None
    route: Annotated[str | None, Field(max_length=32)] = None


@router.patch("/restores/{restore_id}")
async def update_restore(
    restore_id: UUID, body: PlanPatch, admin: AdminUser, db: Db, service: Restores
) -> RestoreOut:
    await _restore(db, restore_id)
    await db.commit()
    await service.update_plan(restore_id, items=_items(body.items), route=body.route)
    return await _out(db, await _restore(db, restore_id), service)


@router.post("/restores/{restore_id}/check")
async def check_restore(
    restore_id: UUID, admin: AdminUser, db: Db, service: Restores
) -> RestoreOut:
    await _restore(db, restore_id)
    await db.commit()
    await service.run_checks(restore_id)
    return await _out(db, await _restore(db, restore_id), service)


class StartIn(Input):
    name: Annotated[str | None, Field(max_length=255)] = None
    """The stack name typed again (modes 1 and 3)."""
    skip_safety_copy: bool = False
    confirm_nonempty: Annotated[
        list[Annotated[str, Field(max_length=1024)]], Field(max_length=200)
    ] = Field(default_factory=list)
    confirm_overwrite_files: bool = False
    accept_warnings: Annotated[list[Annotated[str, Field(max_length=32)]], Field(max_length=50)] = (
        Field(default_factory=list)
    )


class Started(BaseModel):
    operation_id: UUID


@router.post("/restores/{restore_id}/start", status_code=status.HTTP_202_ACCEPTED)
async def start_restore(
    restore_id: UUID,
    body: StartIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Restores,
    keys: Annotated[KeySet, Depends(get_keys)],
) -> Started:
    r = await _restore(db, restore_id)
    step_up: StepUp | None = None
    if r.mode in (RestoreMode.IN_PLACE.value, RestoreMode.FULL_STACK.value):
        step_up = await require_step_up(request, db, admin, keys)
    actor, actor_name, ip = admin.id, admin.username, client_ip(request)
    await db.commit()

    async def confirm(tx: AsyncSession, plan: Restore, parent: Operation) -> None:
        if step_up is not None:
            await step_up.spend(tx)
        await audit.record(
            tx,
            action="restore.start",
            actor=actor,
            actor_name=actor_name,
            target=f"stack:{plan.stack_id}",
            ip=ip,
            detail={
                "restore": str(plan.id),
                "mode": plan.mode,
                "copy": str(plan.copy_id) if plan.copy_id else None,
                "target_node": str(plan.target_node_id),
                "skip_safety_copy": plan.skip_safety_copy,
            },
        )

    op_id = await service.start(
        restore_id,
        actor=str(actor),
        name=body.name,
        skip_safety_copy=body.skip_safety_copy,
        confirm_nonempty=body.confirm_nonempty,
        confirm_overwrite_files=body.confirm_overwrite_files,
        accept_warnings=body.accept_warnings,
        confirm=confirm,
    )
    return Started(operation_id=op_id)


class StateOut(BaseModel):
    state: str


async def _audit(db: AsyncSession, request: Request, admin: Any, action: str, r: Restore) -> None:
    await audit.record(
        db,
        action=action,
        actor=admin.id,
        actor_name=admin.username,
        target=f"stack:{r.stack_id}",
        ip=client_ip(request),
        detail={"restore": str(r.id)},
    )
    await db.commit()


@router.post("/restores/{restore_id}/cancel")
async def cancel_restore(
    restore_id: UUID, request: Request, admin: AdminUser, db: Db, service: Restores
) -> StateOut:
    r = await _restore(db, restore_id)
    await db.commit()
    state = await service.cancel(restore_id)
    await _audit(db, request, admin, "restore.cancel", r)
    return StateOut(state=state)


@router.post("/restores/{restore_id}/portainer-retry")
async def portainer_retry(
    restore_id: UUID, request: Request, admin: AdminUser, db: Db, service: Restores
) -> StateOut:
    r = await _restore(db, restore_id)
    await db.commit()
    await service.portainer_retry(restore_id)
    await _audit(db, request, admin, "restore.portainer_retry", r)
    return StateOut(state="running")


class RouteIn(Input):
    route: Annotated[str, Field(pattern="^agent$")]


@router.post("/restores/{restore_id}/route")
async def restore_route(
    restore_id: UUID, body: RouteIn, request: Request, admin: AdminUser, db: Db, service: Restores
) -> StateOut:
    r = await _restore(db, restore_id)
    await db.commit()
    await service.switch_to_agent(restore_id)
    await _audit(db, request, admin, "restore.route", r)
    return StateOut(state="running")


class NameIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=255)]


@router.post("/restores/{restore_id}/start-anyway", status_code=status.HTTP_202_ACCEPTED)
async def start_anyway(
    restore_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Restores,
    keys: Annotated[KeySet, Depends(get_keys)],
) -> Started:
    r = await _restore(db, restore_id)
    stack = await db.get(Stack, r.stack_id)
    if stack is None or body.name != stack.name:
        raise RestoreRefusedError(
            "type the stack name exactly to confirm", code="name_mismatch", status=422
        )
    step_up = await require_step_up(request, db, admin, keys)
    actor, actor_name, ip, stack_id = admin.id, admin.username, client_ip(request), r.stack_id
    await db.commit()

    async def confirm(tx: AsyncSession) -> None:
        await step_up.spend(tx)
        await audit.record(
            tx,
            action="restore.start_anyway",
            actor=actor,
            actor_name=actor_name,
            target=f"stack:{stack_id}",
            ip=ip,
            detail={"restore": str(restore_id)},
        )

    return Started(operation_id=await service.start_anyway(restore_id, confirm=confirm))


@router.post("/restores/{restore_id}/retry", status_code=status.HTTP_201_CREATED)
async def retry_restore(
    restore_id: UUID, request: Request, admin: AdminUser, db: Db, service: Restores
) -> PlanCreated:
    r = await _restore(db, restore_id)
    await db.commit()
    new = await service.again(restore_id, str(admin.id))
    await _audit(db, request, admin, "restore.retry", r)
    return PlanCreated(restore_id=new)


@router.post("/restores/{restore_id}/undo", status_code=status.HTTP_201_CREATED)
async def undo_restore(
    restore_id: UUID, request: Request, admin: AdminUser, db: Db, service: Restores
) -> PlanCreated:
    r = await _restore(db, restore_id)
    await db.commit()
    new = await service.again(restore_id, str(admin.id), undo=True)
    await _audit(db, request, admin, "restore.undo", r)
    return PlanCreated(restore_id=new)


@router.post("/restores/{restore_id}/children/{operation_id}/close")
async def close_child(
    restore_id: UUID,
    operation_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Restores,
    keys: Annotated[KeySet, Depends(get_keys)],
) -> StateOut:
    """Close a child whose outcome is unknown as failed (stage 6 rule): the restore then
    takes the failure path of that step."""
    r = await _restore(db, restore_id)
    stack = await db.get(Stack, r.stack_id)
    if stack is None or body.name != stack.name:
        raise RestoreRefusedError(
            "type the stack name exactly to confirm", code="name_mismatch", status=422
        )
    step_up = await require_step_up(request, db, admin, keys)
    actor, actor_name, ip, stack_id = admin.id, admin.username, client_ip(request), r.stack_id
    await db.commit()

    async def confirm(tx: AsyncSession) -> None:
        await step_up.spend(tx)
        await audit.record(
            tx,
            action="restore.close_child",
            actor=actor,
            actor_name=actor_name,
            target=f"stack:{stack_id}",
            ip=ip,
            detail={"restore": str(restore_id), "operation": str(operation_id)},
        )

    try:
        await service.close_child(operation_id, str(admin.id), confirm, restore_id=restore_id)
    except LookupError:
        raise RestoreRefusedError("operation not found", code="not_found", status=404) from None
    except ValueError:
        raise RestoreRefusedError(
            "only an unknown outcome can be closed", code="not_unknown"
        ) from None
    return StateOut(state="failed")


# --- claims and node history of a stack ----------------------------------------------------


class ClaimOut(BaseModel):
    id: UUID
    node_id: UUID
    node_name: str | None
    key: str
    kind: str
    restore_id: UUID | None
    migration_id: UUID | None = None
    origin_unreachable: bool
    detail: dict[str, Any] | None
    stopped_at: datetime | None
    created_at: datetime


class HistoryOut(BaseModel):
    from_node_id: UUID | None
    to_node_id: UUID
    at: datetime
    reason: str
    operation_id: UUID | None


class ClaimsOut(BaseModel):
    claims: list[ClaimOut]
    history: list[HistoryOut]


@router.get("/stacks/{stack_id}/claims")
async def stack_claims(stack_id: UUID, _user: CurrentUser, db: Db) -> ClaimsOut:
    claims = []
    for c in await db.scalars(
        select(StackKeyClaim).where(
            StackKeyClaim.stack_id == stack_id, StackKeyClaim.closed_at.is_(None)
        )
    ):
        node = await db.get(Node, c.node_id)
        claims.append(
            ClaimOut(
                id=c.id,
                node_id=c.node_id,
                node_name=node.name if node else None,
                key=c.key,
                kind=c.kind,
                restore_id=c.restore_id,
                migration_id=c.migration_id,
                origin_unreachable=c.origin_unreachable,
                detail=c.detail,
                stopped_at=c.stopped_at,
                created_at=c.created_at,
            )
        )
    history = [
        HistoryOut(
            from_node_id=h.from_node_id,
            to_node_id=h.to_node_id,
            at=h.at,
            reason=h.reason,
            operation_id=h.operation_id,
        )
        for h in await db.scalars(
            select(StackNodeHistory)
            .where(StackNodeHistory.stack_id == stack_id)
            .order_by(StackNodeHistory.at.desc())
        )
    ]
    return ClaimsOut(claims=claims, history=history)


@router.post("/stacks/{stack_id}/claims/{claim_id}/forget")
async def forget_claim(
    stack_id: UUID,
    claim_id: UUID,
    body: NameIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Restores,
) -> StateOut:
    stack = await db.get(Stack, stack_id)
    if stack is None or body.name != stack.name:
        raise RestoreRefusedError(
            "type the stack name exactly to confirm", code="name_mismatch", status=422
        )
    await db.commit()
    await service.forget_claim(stack_id, claim_id)
    await audit.record(
        db,
        action="restore.claim_forget",
        actor=admin.id,
        actor_name=admin.username,
        target=f"stack:{stack_id}",
        ip=client_ip(request),
        detail={"claim": str(claim_id)},
    )
    await db.commit()
    return StateOut(state="forgotten")
