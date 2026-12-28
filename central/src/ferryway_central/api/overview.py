"""The Overview (``GET /api/v1/overview``; stage 12 design, "API"). Every role reads it.

The page polls it every 30 seconds; the document is computed from the database and the channel
registry on each call (see :mod:`ferryway_central.overview` for the rules)."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ferryway_central import overview as service
from ferryway_central.auth.deps import CurrentUser, Db, require_ready
from ferryway_central.clock import utcnow
from ferryway_central.deps import get_runtime
from ferryway_central.runtime import Runtime

router = APIRouter(tags=["overview"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


class LastRoundOut(BaseModel):
    id: UUID
    """The run (``/schedule-runs/{id}``)."""
    schedule_id: UUID
    schedule_deleted: bool
    """The round was removed since: its page is gone, the run's page stays."""
    name: str
    """The round's name."""
    status: str
    reason: str | None
    trigger: str
    planned_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    succeeded: int
    failed: int
    skipped: int
    cancelled: int
    unknown: int


class OverviewStackOut(BaseModel):
    id: UUID
    name: str
    node_id: UUID
    node: str
    last_complete_copy_at: datetime | None
    """None: the stack has no complete copy yet."""
    last_planned_run_at: datetime | None


class StackEventOut(BaseModel):
    at: datetime
    outcome: str
    """``succeeded``, ``incomplete``, ``failed``, ``skipped``, ``cancelled`` or ``unknown``."""
    round: str | None
    """The round's name; None for a backup started by hand."""
    reason: str | None
    operation_id: UUID | None


class StackRowOut(OverviewStackOut):
    kind: str
    health: str
    """As in ``GET /stacks``."""
    scheduled: bool
    without_recent_copy: bool
    last_copy_bytes: int | None
    next_run_at: datetime | None
    history: list[StackEventOut]
    """The last 28 days, oldest first. Times, not days: the browser knows the time zone."""


class NextRoundOut(BaseModel):
    id: UUID
    name: str
    at: datetime
    stacks: int


class UnreachableNodeOut(BaseModel):
    id: UUID
    name: str
    since: datetime | None
    """Last time the node was heard from; None when it never connected."""


class DestinationSpaceOut(BaseModel):
    id: UUID
    name: str
    kind: str
    enabled: bool
    status: str
    used_bytes: int | None
    free_bytes: int | None
    total_bytes: int | None
    space_at: datetime | None
    """When the space was measured; None: not reported."""


class AlertCountsOut(BaseModel):
    open: int
    open_by_severity: dict[str, int]


class MaintenanceCountsOut(BaseModel):
    to_verify: int
    not_checked_14d: int
    prune_failed: int
    unknown_copies: int


class MigrationCardOut(BaseModel):
    id: UUID
    stack_id: UUID
    stack_name: str | None
    from_node_name: str | None
    to_node_name: str | None
    state: str
    since: datetime
    waiting_days: int | None
    percent: int | None


class MigrationsOut(BaseModel):
    pending: list[MigrationCardOut] = []
    running: list[MigrationCardOut] = []
    attention: list[MigrationCardOut] = []


class OverviewOut(BaseModel):
    generated_at: datetime
    last_round: LastRoundOut | None
    next_rounds: list[NextRoundOut]
    stacks_total: int
    stacks: list[StackRowOut]
    stacks_without_recent_copy: list[OverviewStackOut]
    stacks_unscheduled: list[OverviewStackOut]
    nodes_total: int
    nodes_unreachable: list[UnreachableNodeOut]
    destinations: list[DestinationSpaceOut]
    alerts: AlertCountsOut
    maintenance: MaintenanceCountsOut
    migrations: MigrationsOut = MigrationsOut()


@router.get("/overview")
async def get_overview(_user: CurrentUser, db: Db, runtime: RuntimeDep) -> OverviewOut:
    return OverviewOut.model_validate(await service.overview(db, runtime.channels, utcnow()))
