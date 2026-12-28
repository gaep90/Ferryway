"""Backups of a stack (``/api/v1/stacks/{id}/…``): "back up now", copies, downtime history,
the first-copy estimate and the backup settings (downtime limit, health timeout).

Every role reads copies, history and the estimate; starting a backup and changing the
settings need the admin role. Actions are audited with ids only.
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ferryway_central import audit
from ferryway_central.api.operations import Backups, RuntimeDep
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import AdminUser, CurrentUser, Db, client_ip, require_ready
from ferryway_central.backup import model as m
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, Stack
from ferryway_central.db.models_destinations import Destination, Repository
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy, CopyStatus
from ferryway_central.maintenance import plan as plans
from ferryway_central.stacks.errors import StackError

router = APIRouter(tags=["backups"], dependencies=[Depends(require_ready)])


async def _stack(db: Db, stack_id: UUID) -> Stack:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise StackError("stack not found", status=404, code="not_found")
    return stack


class BackupStarted(BaseModel):
    operation_id: UUID
    queued: bool
    """True when the node is busy (or offline): the backup waits its turn."""


@router.post("/stacks/{stack_id}/backup", status_code=status.HTTP_202_ACCEPTED)
async def back_up_now(
    stack_id: UUID, request: Request, admin: AdminUser, db: Db, service: Backups
) -> BackupStarted:
    actor, name = admin.id, admin.username
    await _stack(db, stack_id)
    await db.commit()
    op_id, queued = await service.request(stack_id, str(actor))
    await audit.record(
        db,
        action="backup.request",
        actor=actor,
        actor_name=name,
        target=f"stack:{stack_id}",
        ip=client_ip(request),
        detail={"operation": str(op_id), "queued": queued},
    )
    await db.commit()
    return BackupStarted(operation_id=op_id, queued=queued)


class CopyPlace(BaseModel):
    copy_id: UUID
    destination_id: UUID | None
    destination_name: str | None
    status: str


class CopyOut(BaseModel):
    id: UUID
    operation_id: UUID | None
    repository_id: UUID
    kind: str
    data_snapshot_id: str
    meta_snapshot_id: str | None
    snapshot_time: datetime | None
    size_bytes: int | None
    data_added_bytes: int | None
    file_count: int | None
    duration_s: float | None
    complete: bool
    unreadable_count: int
    downtime_ms: int | None
    status: str
    """``ok`` or ``meta_pending`` (the metadata snapshot is retried every 10 minutes); stage 9
    adds ``forget_pending``, ``forgotten`` and ``missing``."""
    created_at: datetime
    # --- stage 9 (retention) ---
    pinned: bool = False
    pin_note: str | None = None
    retention_time: datetime | None = None
    retention_reasons: list[dict[str, Any]] = []
    """``[{rule, period}]`` of the current plan (rules of ``retention.Rule`` and ``in_use``)."""
    retention_state: str | None = None
    """``kept``, ``to_forget``, ``deferred`` or ``in_use`` for a live copy; null otherwise."""
    keep_until: datetime | None = None
    """End of the 14 days of a copy made before a restore."""
    warnings: list[str] = []
    forgotten_at: datetime | None = None
    definition_only: bool = False
    """The stack had nothing to copy: the copy holds its definition only (owner decision of
    11 Dec); restored as a whole stack only."""
    destination_id: UUID | None = None
    destination_name: str | None = None
    """Where the copy lives: a stack's copies may sit on several destinations after a change
    that kept them (owner decision of 11 Dec)."""
    other_places: list[CopyPlace] = []
    """The same backup on the stack's second destination (phase 3)."""


@router.get("/stacks/{stack_id}/copies")
async def list_copies(
    stack_id: UUID,
    _user: CurrentUser,
    db: Db,
    runtime: RuntimeDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    include_forgotten: bool = False,
) -> list[CopyOut]:
    await _stack(db, stack_id)
    query = (
        select(BackupCopy)
        .where(BackupCopy.stack_id == stack_id)
        .order_by(BackupCopy.created_at.desc(), BackupCopy.id)
        .limit(limit * 2)  # a backup may have a row on each of two destinations
    )
    if not include_forgotten:
        # The 180-day history of removed copies only on request; missing copies and copies
        # being removed stay visible.
        query = query.where(BackupCopy.status != CopyStatus.FORGOTTEN.value)
    rows = list(await db.scalars(query))
    if not include_forgotten:
        # The old snapshot ids of a moved copy wait for their removal on the old destination:
        # the copy itself is listed once, on its new destination.
        rows = [c for c in rows if "moved" not in (c.warnings or [])]
    # Phase 2 (design point 28): a hot pre-copy is never listed as a copy of the stack.
    rows = [c for c in rows if not c.hot]
    # Phase 3: a backup is one line. Its copy elsewhere is listed alone once the original is gone.
    listed = {c.id for c in rows if c.status != CopyStatus.FORGOTTEN.value}
    elsewhere: dict[UUID, list[BackupCopy]] = {}
    for c in rows:
        if c.origin_copy_id in listed and c.status != CopyStatus.FORGOTTEN.value:
            elsewhere.setdefault(c.origin_copy_id, []).append(c)
    folded = {c.id for others in elsewhere.values() for c in others}
    rows = [c for c in rows if c.id not in folded][:limit]
    places: dict[UUID, tuple[UUID, str]] = {
        repo_id: (dest_id, dest_name)
        for repo_id, dest_id, dest_name in await db.execute(
            select(Repository.id, Destination.id, Destination.name)
            .join(Destination, Destination.id == Repository.destination_id)
            .where(Repository.stack_id == stack_id)
        )
    }
    # Stage 9: why each live copy is kept, from the current plan (catalog only, not stored).
    views = await plans.stack_views(db, stack_id, now=utcnow(), in_use_of=runtime.copies_in_use)
    retention = {c: (v, v.reasons.get(c, [])) for v in views for c in v.copies}
    times = {c: v.copies[c].retention_time for v in views for c in v.copies}
    out: list[CopyOut] = []
    for c in rows:
        view, reasons = retention.get(c.id, (None, []))
        until = next((r.get("until") for r in reasons if r.get("rule") == "pre_restore"), None)
        out.append(
            CopyOut(
                id=c.id,
                operation_id=c.operation_id,
                repository_id=c.repository_id,
                kind=c.kind,
                data_snapshot_id=c.data_snapshot_id,
                meta_snapshot_id=c.meta_snapshot_id,
                snapshot_time=c.snapshot_time,
                size_bytes=c.size_bytes,
                data_added_bytes=c.data_added_bytes,
                file_count=c.file_count,
                duration_s=c.duration_s,
                complete=c.complete,
                unreadable_count=c.unreadable_count,
                definition_only=c.definition_only,
                downtime_ms=c.downtime_ms,
                status=c.status,
                created_at=c.created_at,
                pinned=c.pinned,
                pin_note=c.pin_note,
                retention_time=times.get(c.id, c.retention_time),
                retention_reasons=reasons,
                retention_state=view.state_of(c.id) if view is not None else None,
                keep_until=datetime.fromisoformat(until) if isinstance(until, str) else None,
                warnings=list(c.warnings or []),
                forgotten_at=c.forgotten_at,
                destination_id=places.get(c.repository_id, (None, None))[0],
                destination_name=places.get(c.repository_id, (None, None))[1],
                other_places=[
                    CopyPlace(
                        copy_id=o.id,
                        destination_id=places.get(o.repository_id, (None, None))[0],
                        destination_name=places.get(o.repository_id, (None, None))[1],
                        status=o.status,
                    )
                    for o in elsewhere.get(c.id, [])
                ],
            )
        )
    return out


class DowntimeOut(BaseModel):
    operation_id: UUID
    state: str
    failure_reason: str | None
    at: datetime
    downtime_ms: int | None
    limit_reached: bool


@router.get("/stacks/{stack_id}/downtime")
async def downtime_history(
    stack_id: UUID,
    _user: CurrentUser,
    db: Db,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[DowntimeOut]:
    """Real downtime of every finished backup that stopped the stack (specification: it stays
    in the stack's history), newest first."""
    await _stack(db, stack_id)
    rows = await db.scalars(
        select(Operation)
        .where(
            Operation.stack_id == stack_id,
            Operation.type == m.TYPE_BACKUP,
            Operation.status.in_(m.FINAL),
        )
        .order_by(Operation.id.desc())
        .limit(limit)
    )
    out: list[DowntimeOut] = []
    for op in rows:
        result = op.result or {}
        if not result.get("stack_touched"):
            continue
        downtime = result.get("downtime_ms")
        out.append(
            DowntimeOut(
                operation_id=op.id,
                state=op.status,
                failure_reason=op.failure_reason,
                at=op.finished_at or op.created_at,
                downtime_ms=downtime if isinstance(downtime, int) else None,
                limit_reached=op.failure_reason == "downtime_limit",
            )
        )
    return out


class EstimateOut(BaseModel):
    first_copy: bool
    included_bytes: int | None
    """Size of the included volumes and binds; null while the node cannot measure it."""
    throughput_bytes_per_s: float | None
    """Measured on the node while the stacks were running (first pass of its latest backups);
    null while nothing was measured: no speed is ever assumed."""
    limit_s: int
    covered_bytes: int | None
    """What the downtime limit covers at that throughput."""
    estimate_s: float | None
    over_limit: bool | None


@router.get("/stacks/{stack_id}/estimate")
async def first_copy_estimate(stack_id: UUID, _admin: AdminUser, db: Db) -> EstimateOut:
    """At the first copy every file is read again after the stop (nothing is trusted yet), so
    the page shows what the downtime limit covers at the speed measured on the node. The sizes
    of volumes and binds need a size read on the node that the agent does not offer yet:
    ``included_bytes`` is null. Admin only (it goes with "back up now")."""
    stack = await _stack(db, stack_id)
    count = int(
        await db.scalar(
            select(func.count())
            .select_from(BackupCopy)
            .where(BackupCopy.stack_id == stack_id, BackupCopy.status.in_(LIVE_COPY_STATES))
        )
        or 0
    )
    results = await db.scalars(
        select(Operation.result)
        .where(
            Operation.node_id == stack.node_id,
            Operation.type == m.TYPE_BACKUP,
            Operation.status.in_(m.FINAL),
            Operation.sent_at.is_not(None),
        )
        .order_by(Operation.created_at.desc())
        .limit(m.SPEED_SAMPLES)
    )
    throughput = m.measured_speed(results)
    limit_s = stack.max_downtime_minutes * 60
    return EstimateOut(
        first_copy=count == 0,
        included_bytes=None,
        throughput_bytes_per_s=throughput,
        limit_s=limit_s,
        covered_bytes=int(throughput * limit_s) if throughput is not None else None,
        estimate_s=None,
        over_limit=None,
    )


class BackupSettingsIn(Input):
    max_downtime_minutes: Annotated[int, Field(ge=1, le=1440)]
    health_timeout_minutes: Annotated[int, Field(ge=1, le=60)]
    full_check: bool | None = None
    """Read every file again while the stack is stopped; left as it is when not sent."""


class BackupSettingsOut(BaseModel):
    max_downtime_minutes: int
    health_timeout_minutes: int
    full_check: bool


@router.put("/stacks/{stack_id}/backup-settings")
async def update_backup_settings(
    stack_id: UUID, body: BackupSettingsIn, request: Request, admin: AdminUser, db: Db
) -> BackupSettingsOut:
    stack = await _stack(db, stack_id)
    stack.max_downtime_minutes = body.max_downtime_minutes
    stack.health_timeout_minutes = body.health_timeout_minutes
    if body.full_check is not None:
        stack.full_check = body.full_check
    detail: dict[str, Any] = {
        "max_downtime_minutes": body.max_downtime_minutes,
        "health_timeout_minutes": body.health_timeout_minutes,
        "full_check": stack.full_check,
    }
    await audit.record(
        db,
        action="stack.backup_settings",
        actor=admin.id,
        actor_name=admin.username,
        target=f"stack:{stack.id}",
        ip=client_ip(request),
        detail=detail,
    )
    await db.commit()
    return BackupSettingsOut(**detail)
