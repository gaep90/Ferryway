"""Database side of operations: creation, state changes (conditional, so a late or repeated
frame never moves a finished operation), and the definition write that ends a read."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus, Stack
from ferryway_central.definitions import bundle as bundles
from ferryway_central.destinations import grants
from ferryway_central.runtime import Runtime

TYPE_INVENTORY = "inventory"
TYPE_DEFINITION_READ = "definition.read"
DEADLINES = {
    TYPE_INVENTORY: timedelta(seconds=60),
    TYPE_DEFINITION_READ: timedelta(seconds=120),
}
OPEN = tuple(s.value for s in OperationStatus.open())
FAST_TYPES = (TYPE_INVENTORY, TYPE_DEFINITION_READ)
"""Fast reads: handled by :mod:`.dispatcher`. Long operations (``backup``) have their own
life cycle in :mod:`ferryway_central.backup.service` and are never touched by the fast-read
sweep, recovery or disconnection handling."""


def _count(result: object) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)


async def create(
    db: AsyncSession,
    *,
    node_id: UUID,
    type_: str,
    requested_by: str,
    now: datetime,
    stack_id: UUID | None = None,
    params: dict[str, Any] | None = None,
) -> Operation:
    """A pending operation (flushes; the caller commits)."""
    op = Operation(
        type=type_,
        node_id=node_id,
        stack_id=stack_id,
        status=OperationStatus.PENDING.value,
        requested_by=requested_by,
        params=params or {},
        deadline_at=now + DEADLINES[type_],
        created_at=now,
    )
    db.add(op)
    await db.flush()
    return op


async def open_read(db: AsyncSession, stack_id: UUID) -> Operation | None:
    """The stack's definition read that has not finished, if any."""
    return await db.scalar(
        select(Operation)
        .where(
            Operation.stack_id == stack_id,
            Operation.type == TYPE_DEFINITION_READ,
            Operation.status.in_(OPEN),
        )
        .limit(1)
    )


async def transition(
    runtime: Runtime,
    op_id: UUID,
    node_id: UUID | None,
    to: OperationStatus,
    *,
    from_: tuple[str, ...] = OPEN,
    detail: str | None = None,
    params: dict[str, Any] | None = None,
) -> bool:
    """Move an operation from one of ``from_`` to ``to``; False when it was not in such a
    state (or belongs to another node)."""
    now = utcnow()
    values: dict[str, Any] = {"status": to.value}
    if to == OperationStatus.RUNNING:
        values["started_at"] = now
    if to.value not in OPEN:
        values["finished_at"] = now
    if detail is not None:
        values["detail"] = detail[:512]
    if params is not None:
        values["params"] = params
    stmt = update(Operation).where(Operation.id == op_id, Operation.status.in_(from_))
    if node_id is not None:
        stmt = stmt.where(Operation.node_id == node_id)
    async with runtime.session_factory() as db:
        changed = _count(await db.execute(stmt.values(**values)))
        if changed == 1:
            await grants.end_for_status(db, op_id, to.value, now)  # data grants (stage 5)
        await db.commit()
    return changed == 1


async def finish(
    runtime: Runtime, op_id: UUID, node_id: UUID | None, status: OperationStatus, detail: str | None
) -> bool:
    return await transition(runtime, op_id, node_id, status, detail=detail)


async def save_definition(
    runtime: Runtime,
    *,
    op_id: UUID,
    node_id: UUID,
    stack_id: UUID,
    bundle: dict[str, Any],
    source: str,
    drift: str,
    flags: dict[str, Any],
    compose_version: str,
    signature: Any,
) -> str:
    """In one transaction: the version (when the bundle changed), the stack's definition
    columns and the operation's success. Returns the operation's final status."""
    keys = runtime.keys
    assert keys is not None
    now = utcnow()
    async with runtime.session_factory() as db:
        done = _count(
            await db.execute(
                update(Operation)
                .where(
                    Operation.id == op_id,
                    Operation.node_id == node_id,
                    Operation.status.in_(OPEN),
                )
                .values(status=OperationStatus.SUCCEEDED.value, finished_at=now)
            )
        )
        if done != 1:
            await db.rollback()
            return OperationStatus.FAILED.value
        stack = await db.get(Stack, stack_id)
        if stack is None or stack.deleted_at is not None:
            await db.rollback()
            await finish(runtime, op_id, node_id, OperationStatus.FAILED, "stack_deleted")
            return OperationStatus.FAILED.value
        try:
            saved = await bundles.save(
                db,
                keys,
                stack,
                bundle,
                source=source,
                drift=drift,
                compose_version=compose_version,
                operation_id=op_id,
                now=now,
            )
        except IntegrityError:
            # Another read of the stack wrote the same version number first.
            await db.rollback()
            await finish(runtime, op_id, node_id, OperationStatus.FAILED, "definition_conflict")
            return OperationStatus.FAILED.value
        stack.definition_source = source
        stack.definition_failed_reads = 0
        stack.definition_drift = drift
        stack.definition_flags = flags
        stack.definition_read_at = now
        if isinstance(signature, str) and len(signature) == 64:
            stack.definition_signature = signature
        if saved is not None and saved.created:
            await db.execute(
                update(Operation)
                .where(Operation.id == op_id)
                .values(detail=f"version {saved.row.version}")
            )
        await db.commit()
    return OperationStatus.SUCCEEDED.value
