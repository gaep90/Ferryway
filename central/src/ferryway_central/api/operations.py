"""Operations (``/api/v1/operations``): the Activity page.

Every role lists operations, reads one with its steps and live progress, and reads its log
(lines never hold secrets: the agent sends only its own messages and restic's structured
errors, and the central withholds any line that contains the repository password). Admins
cancel; closing an operation whose outcome is unknown needs the admin role, a step-up code and
the stack name typed again. Every action is audited with ids only.

The stored state ``pending`` is shown as ``waiting`` (``state``); ``status`` keeps the stored
value for the stage 4 clients.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import and_, exists, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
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
from ferryway_central.backup import model as m
from ferryway_central.backup.service import BackupRefusedError, BackupService
from ferryway_central.db.models import Node, Operation, OperationStatus, Stack, User
from ferryway_central.db.models_operations import (
    BackupCopy,
    CopyKind,
    OperationLog,
    OperationStep,
)
from ferryway_central.db.models_schedules import ScheduleRunItem
from ferryway_central.deps import get_runtime
from ferryway_central.moves import service as moves
from ferryway_central.restores.model import TYPE_TEST
from ferryway_central.runtime import Runtime
from ferryway_central.seconds.service import TYPE_SECOND
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["operations"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
LEVELS = ("debug", "info", "warn", "error")


def backups(runtime: RuntimeDep) -> BackupService:
    if runtime.backups is None:
        raise StackError("operations are not available", code="unavailable", status=503)
    return runtime.backups


Backups = Annotated[BackupService, Depends(backups)]


class OperationOut(BaseModel):
    id: UUID
    type: str
    status: str
    """Stored state (``pending`` for a queued operation)."""
    state: str
    """Display state: ``waiting``, ``sent``, ``running``, ``succeeded``, ``failed``,
    ``cancelled``, ``skipped`` or ``unknown``."""
    detail: str | None
    failure_reason: str | None
    warnings: int | None
    node_id: UUID | None
    """Null for the central's own operations (stage 9 maintenance); shown as "central"."""
    node_name: str | None
    stack_id: UUID | None
    stack_name: str | None
    requested_by: str
    requested_by_name: str | None
    copy_kind: str | None
    retry_of: UUID | None
    parent_id: UUID | None
    """The parent whose locks this operation runs under (stage 9 window job, stage 10 restore)."""
    restore_id: UUID | None
    """The stage 10 restore plan of a restore parent, its children and its checks."""
    migration_id: UUID | None = None
    """The phase 2 migration of a stretch, its children and its checks."""
    created_at: datetime
    sent_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    unknown_since: datetime | None
    cancel_requested: bool
    duration_s: float | None
    downtime_ms: int | None


class StepOut(BaseModel):
    name: str
    state: str
    started_at: datetime | None
    finished_at: datetime | None
    duration_s: float | None
    message: str | None


class CopyRef(BaseModel):
    id: UUID
    data_snapshot_id: str
    meta_snapshot_id: str | None
    status: str
    complete: bool
    size_bytes: int | None
    data_added_bytes: int | None
    definition_only: bool = False


class OperationDetailOut(OperationOut):
    steps: list[StepOut]
    progress: dict[str, Any] | None
    result: dict[str, Any] | None
    copy_: CopyRef | None = Field(alias="copy")
    log_lines: int
    can_cancel: bool
    can_close: bool

    model_config = {"populate_by_name": True}


class OperationPage(BaseModel):
    items: list[OperationOut]
    next_cursor: UUID | None


def _duration(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def _out(op: Operation, stack: str | None, node: str | None, user: str | None) -> dict[str, Any]:
    result = op.result or {}
    downtime = result.get("downtime_ms")
    return {
        "id": op.id,
        "type": op.type,
        "status": op.status,
        "state": m.display_state(op.status),
        "detail": op.detail,
        "failure_reason": op.failure_reason,
        "warnings": op.warnings,
        "node_id": op.node_id,
        "node_name": node,
        "stack_id": op.stack_id,
        "stack_name": stack,
        "requested_by": op.requested_by,
        "requested_by_name": "system" if op.requested_by == audit.SYSTEM else user,
        "copy_kind": op.copy_kind,
        "retry_of": op.retry_of,
        "parent_id": op.parent_id,
        "restore_id": op.restore_id,
        "migration_id": op.migration_id,
        "created_at": op.created_at,
        "sent_at": op.sent_at,
        "started_at": op.started_at,
        "finished_at": op.finished_at,
        "unknown_since": op.unknown_since,
        "cancel_requested": op.cancel_requested_at is not None,
        "duration_s": _duration(op.started_at or op.sent_at, op.finished_at),
        "downtime_ms": downtime if isinstance(downtime, int) else None,
    }


async def _user_names(db: Db, ops: list[Operation]) -> dict[str, str]:
    ids: list[UUID] = []
    for op in ops:
        try:
            ids.append(UUID(op.requested_by))
        except ValueError:
            continue
    if not ids:
        return {}
    rows = await db.execute(select(User.id, User.username).where(User.id.in_(ids)))
    return {str(i): n for i, n in rows.all()}


def _status_filter(state: str) -> str:
    if state == "waiting":
        return OperationStatus.PENDING.value
    try:
        return OperationStatus(state).value
    except ValueError:
        raise StackError("unknown state", status=422, code="invalid_state") from None


@router.get("/operations")
async def list_operations(
    _user: CurrentUser,
    db: Db,
    state: Annotated[list[str] | None, Query()] = None,
    type: Annotated[str | None, Query(max_length=32)] = None,
    stack_id: UUID | None = None,
    node_id: UUID | None = None,
    manual: bool | None = None,
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> OperationPage:
    query = (
        select(Operation, Stack.name, Node.name)
        .outerjoin(Stack, Stack.id == Operation.stack_id)
        .outerjoin(Node, Node.id == Operation.node_id)
        .order_by(Operation.id.desc())
        .limit(limit + 1)
    )
    if state:
        query = query.where(Operation.status.in_([_status_filter(s) for s in state]))
    if type:
        query = query.where(Operation.type == type)
    if stack_id is not None:
        query = query.where(Operation.stack_id == stack_id)
    if node_id is not None:
        query = query.where(Operation.node_id == node_id)
    if manual is not None:
        # A backup of one stack started by hand; the ones of a schedule run by hand stay with it.
        by_hand = and_(
            Operation.type == "backup",
            Operation.copy_kind.is_not_distinct_from(CopyKind.MANUAL.value),
            ~exists().where(
                or_(
                    ScheduleRunItem.operation_id == Operation.id,
                    ScheduleRunItem.first_operation_id == Operation.id,
                )
            ),
        )
        query = query.where(by_hand if manual else not_(by_hand))
    if cursor is not None:
        query = query.where(Operation.id < cursor)
    rows = list((await db.execute(query)).all())
    more = len(rows) > limit
    rows = rows[:limit]
    names = await _user_names(db, [r[0] for r in rows])
    items = [OperationOut(**_out(op, s, n, names.get(op.requested_by))) for op, s, n in rows]
    return OperationPage(items=items, next_cursor=items[-1].id if more and items else None)


async def _operation(db: Db, operation_id: UUID) -> Operation:
    op = await db.get(Operation, operation_id)
    if op is None:
        raise StackError("operation not found", status=404, code="not_found")
    return op


@router.get("/operations/{operation_id}")
async def get_operation(
    operation_id: UUID, _user: CurrentUser, db: Db, runtime: RuntimeDep
) -> OperationDetailOut:
    op = await _operation(db, operation_id)
    stack = await db.get(Stack, op.stack_id) if op.stack_id else None
    node = await db.get(Node, op.node_id) if op.node_id is not None else None
    names = await _user_names(db, [op])
    steps = [
        StepOut(
            name=s.name,
            state=s.state,
            started_at=s.started_at,
            finished_at=s.finished_at,
            duration_s=_duration(s.started_at, s.finished_at),
            message=s.message,
        )
        for s in await db.scalars(
            select(OperationStep)
            .where(OperationStep.operation_id == op.id)
            .order_by(OperationStep.position)
        )
    ]
    copy = await db.scalar(select(BackupCopy).where(BackupCopy.operation_id == op.id))
    lines = int(
        await db.scalar(
            select(func.count()).select_from(OperationLog).where(OperationLog.operation_id == op.id)
        )
        or 0
    )
    result = dict(op.result or {})
    result.pop("from_agent", None)
    is_backup = op.type == m.TYPE_BACKUP
    can_cancel = is_backup and op.status in m.ACTIVE and op.cancel_requested_at is None
    if op.type == moves.TYPE_CHANGE:
        can_cancel = (
            op.status in moves.OPEN
            and op.cancel_requested_at is None
            and not await moves.is_switched(db, op.id)
        )
    if op.type == TYPE_SECOND:
        can_cancel = op.status in moves.OPEN
    progress = runtime.backups.progress.get(op.id) if runtime.backups is not None else None
    base = _out(
        op, stack.name if stack else None, node.name if node else None, names.get(op.requested_by)
    )
    return OperationDetailOut(
        **base,
        steps=steps,
        progress=progress if op.status not in m.FINAL else None,
        result=result or None,
        copy=CopyRef(
            id=copy.id,
            data_snapshot_id=copy.data_snapshot_id,
            meta_snapshot_id=copy.meta_snapshot_id,
            status=copy.status,
            complete=copy.complete,
            size_bytes=copy.size_bytes,
            data_added_bytes=copy.data_added_bytes,
            definition_only=copy.definition_only,
        )
        if copy is not None
        else None,
        log_lines=lines,
        can_cancel=can_cancel,
        can_close=is_backup and op.status == OperationStatus.UNKNOWN.value,
    )


class LogLineOut(BaseModel):
    seq: int
    at: datetime
    level: str
    text: str


class LogPage(BaseModel):
    lines: list[LogLineOut]
    last_seq: int
    """Highest seq returned (or ``after_seq`` when none): the next ``after_seq``."""
    finished: bool
    """The operation has ended: no more lines will come once this page is empty."""


@router.get("/operations/{operation_id}/logs")
async def operation_logs(
    operation_id: UUID,
    _user: CurrentUser,
    db: Db,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
    level: Annotated[str | None, Query()] = None,
) -> LogPage:
    op = await _operation(db, operation_id)
    query = (
        select(OperationLog)
        .where(OperationLog.operation_id == op.id, OperationLog.seq > after_seq)
        .order_by(OperationLog.seq)
        .limit(limit)
    )
    if level is not None:
        if level not in LEVELS:
            raise StackError("unknown log level", status=422, code="invalid_level")
        query = query.where(OperationLog.level.in_(LEVELS[LEVELS.index(level) :]))
    rows = list(await db.scalars(query))
    return LogPage(
        lines=[LogLineOut(seq=r.seq, at=r.at, level=r.level, text=r.text) for r in rows],
        last_seq=rows[-1].seq if rows else after_seq,
        finished=op.status in m.FINAL,
    )


async def _audit(
    db: Db, request: Request, user: User, action: str, op: Operation, **detail: Any
) -> None:
    await audit.record(
        db,
        action=action,
        actor=user.id,
        actor_name=user.username,
        target=f"operation:{op.id}",
        ip=client_ip(request),
        detail={"stack": str(op.stack_id) if op.stack_id else None, **detail},
    )


class CancelOut(BaseModel):
    id: UUID
    state: str


@router.post("/operations/{operation_id}/cancel")
async def cancel_operation(
    operation_id: UUID,
    request: Request,
    admin: AdminUser,
    db: Db,
    service: Backups,
    runtime: RuntimeDep,
) -> CancelOut:
    op = await _operation(db, operation_id)
    if op.type not in (m.TYPE_BACKUP, moves.TYPE_CHANGE, TYPE_TEST, TYPE_SECOND):
        raise StackError(
            "only backups, destination changes, restore tests and second copies can be cancelled",
            code="not_cancellable",
        )
    actor, name = admin.id, admin.username
    await db.commit()
    if op.type == moves.TYPE_CHANGE:
        changes = runtime.destination_changes
        if changes is None:
            raise StackError("operations are not available", code="unavailable", status=503)
        status = await changes.cancel(operation_id)
    elif op.type == TYPE_SECOND:
        if runtime.second_copies is None:
            raise StackError("operations are not available", code="unavailable", status=503)
        if await runtime.second_copies.cancel(operation_id):
            await runtime.second_copies.wait()
        status = (await _operation(db, operation_id)).status
        await db.commit()
    elif op.type == TYPE_TEST:
        if runtime.restore_tests is None:
            raise StackError("operations are not available", code="unavailable", status=503)
        await runtime.restore_tests.cancel_child(operation_id)
        status = (await _operation(db, operation_id)).status
        await db.commit()
    else:
        status = await service.cancel(operation_id)
    op = await _operation(db, operation_id)
    await audit.record(
        db,
        action="operation.cancel",
        actor=actor,
        actor_name=name,
        target=f"operation:{operation_id}",
        ip=client_ip(request),
        detail={"stack": str(op.stack_id) if op.stack_id else None, "state": status},
    )
    await db.commit()
    return CancelOut(id=operation_id, state=m.display_state(status))


class CloseIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=255)]
    """The stack name, typed again."""


@router.post(
    "/operations/{operation_id}/close",
    dependencies=[Depends(require_admin), Depends(require_step_up)],
)
async def close_operation(
    operation_id: UUID,
    body: CloseIn,
    request: Request,
    admin: AdminUser,
    step_up: StepUpCode,
    db: Db,
    service: Backups,
) -> CancelOut:
    """Close an operation whose outcome is unknown as failed (the node has not reported)."""
    op = await _operation(db, operation_id)
    if op.type != m.TYPE_BACKUP or op.status != OperationStatus.UNKNOWN.value:
        raise BackupRefusedError(
            "only an operation with an unknown outcome can be closed", code="not_unknown"
        )
    stack = await db.get(Stack, op.stack_id) if op.stack_id else None
    if stack is None or body.name != stack.name:
        raise StackError("type the stack name exactly to confirm", status=422, code="name_mismatch")
    actor, name, ip = admin.id, admin.username, client_ip(request)
    await db.commit()  # the close, the step-up code and the audit share the service's transaction

    async def confirm(tx: AsyncSession, closed: Operation) -> None:
        await step_up.spend(tx)
        await audit.record(
            tx,
            action="operation.close",
            actor=actor,
            actor_name=name,
            target=f"operation:{closed.id}",
            ip=ip,
            detail={"stack": str(closed.stack_id) if closed.stack_id else None},
        )

    await service.close_as_failed(operation_id, str(admin.id), confirm=confirm)
    return CancelOut(id=operation_id, state=OperationStatus.FAILED.value)
