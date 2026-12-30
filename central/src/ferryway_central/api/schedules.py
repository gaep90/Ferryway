"""Backup rounds (``/api/v1/schedules``, ``/api/v1/schedule-runs``; stage 8 design, "API").

Every role reads rounds, runs and settings; writing needs the admin role. Ping URLs are write
only: the API returns a "set" flag and ``scheme://host[:port]``; nobody can read them back, and
they never appear in an audit entry, a log line or an error. Times are UTC; ``*_local`` values
are ISO 8601 with the offset of the round's zone.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit, settings_store
from ferryway_central.api.schemas import Input
from ferryway_central.auth.deps import AdminUser, CurrentUser, Db, client_ip, require_ready
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Node, Stack, StackStatus, User
from ferryway_central.db.models_destinations import Destination, DestinationRole, StackDestination
from ferryway_central.db.models_schedules import (
    RunStatus,
    Schedule,
    ScheduleExclusion,
    ScheduleItem,
    ScheduleRun,
    ScheduleRunItem,
    ScheduleRunLane,
    ScheduleScope,
)
from ferryway_central.deps import get_keys, get_runtime
from ferryway_central.notify.ping import PingUrlError
from ferryway_central.runtime import Runtime
from ferryway_central.schedule import members
from ferryway_central.schedule import model as sm
from ferryway_central.schedule.service import ScheduleError, ScheduleService, next_run, times_of
from ferryway_central.schedule.times import ScheduleTimes, next_run_after
from ferryway_central.security import crypto
from ferryway_central.security.keys import KeySet

router = APIRouter(tags=["schedules"], dependencies=[Depends(require_ready)])
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
Keys = Annotated[KeySet, Depends(get_keys)]

PING_COLUMNS = ("ping_success_url", "ping_failure_url")


def _service(runtime: RuntimeDep) -> ScheduleService:
    if runtime.schedules is None:
        raise ScheduleError("rounds are not available", code="unavailable", status=503)
    return runtime.schedules


Service = Annotated[ScheduleService, Depends(_service)]


def _wake(runtime: Runtime) -> None:
    if runtime.schedules is not None:
        runtime.schedules.wake()


# --- validation ---------------------------------------------------------------------------


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > sm.NAME_MAX or any(ord(c) < 32 for c in name):
        raise ScheduleError("the name must be 1 to 100 characters", status=422, code="invalid_name")
    return name


def _time(value: str) -> str:
    try:
        ScheduleTimes.parse(value, [0], "UTC")
    except ValueError:
        raise ScheduleError("the time must be HH:MM", status=422, code="invalid_time") from None
    return value


def _weekdays(values: list[Any]) -> list[int]:
    ok = (
        bool(values)
        and all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 6 for v in values)
        and len(set(values)) == len(values)
    )
    if not ok:
        raise ScheduleError(
            "choose one or more days of the week, each once", status=422, code="invalid_weekdays"
        )
    return sorted(values)


async def _zone(db: AsyncSession, value: str | None) -> str:
    """The round's zone, or the installation zone when none is given (Resolved 1)."""
    installation = await settings_store.get(db, settings_store.TIMEZONE)
    try:
        if value is None:
            times = ScheduleTimes.parse("00:00", [0], None, installation_time_zone=installation)
            return times.time_zone
        return ScheduleTimes.parse("00:00", [0], value).time_zone
    except ValueError:
        raise ScheduleError("unknown time zone", status=422, code="unknown_time_zone") from None


def _ping(value: str) -> str:
    try:
        return sm.validate_ping_url(value)
    except PingUrlError:
        raise ScheduleError(
            "the ping URL must be http or https with a host", status=422, code="invalid_ping_url"
        ) from None


async def _stacks(db: AsyncSession, ids: list[UUID]) -> list[UUID]:
    if len(ids) > sm.MAX_ITEMS:
        raise ScheduleError("a round holds at most 500 stacks", status=422, code="too_many_stacks")
    if len(set(ids)) != len(ids):
        raise ScheduleError("a stack appears once in a round", status=422, code="duplicate_stack")
    if ids:
        found = set(
            await db.scalars(select(Stack.id).where(Stack.id.in_(ids), Stack.deleted_at.is_(None)))
        )
        if found != set(ids):
            raise ScheduleError("unknown stack", status=422, code="unknown_stack")
    return ids


async def _name_free(db: AsyncSession, name: str, own: UUID | None = None) -> None:
    taken = await db.scalar(
        select(Schedule.id).where(
            Schedule.name_key == Schedule.key_for(name), Schedule.deleted_at.is_(None)
        )
    )
    if taken is not None and taken != own:
        raise ScheduleError("another round has this name", code="name_taken")


async def _write_named(db: AsyncSession, name: str, own: UUID | None, flush: bool) -> None:
    """Flush or commit a round whose name was checked by :func:`_name_free`. Two concurrent
    writes of the same name both pass the check; the unique index refuses the second one,
    which answers 409 ``name_taken`` like the check."""
    try:
        if flush:
            await db.flush()
        else:
            await db.commit()
    except IntegrityError:
        await db.rollback()
        await _name_free(db, name, own)
        raise


def _set_ping(keys: KeySet, schedule: Schedule, column: str, url: str | None) -> None:
    hint_column = column.replace("_url", "_hint")
    if url is None:
        setattr(schedule, column, None)
        setattr(schedule, hint_column, None)
        return
    crypto.seal(keys.db_secrets, schedule, column, url.encode())
    setattr(schedule, hint_column, sm.ping_hint(url))


async def _schedule(db: AsyncSession, schedule_id: UUID) -> Schedule:
    schedule = await db.get(Schedule, schedule_id)
    if schedule is None or schedule.deleted_at is not None:
        raise ScheduleError("round not found", status=404, code="not_found")
    return schedule


async def _replace_items(db: AsyncSession, schedule: Schedule, stack_ids: list[UUID]) -> None:
    current = {
        i.stack_id: i
        for i in await db.scalars(
            select(ScheduleItem).where(ScheduleItem.schedule_id == schedule.id)
        )
    }
    for stack_id, old in current.items():
        if stack_id not in stack_ids:
            await db.delete(old)
    await db.flush()
    for position, stack_id in enumerate(stack_ids):
        item = current.get(stack_id)
        if item is None:
            db.add(ScheduleItem(schedule_id=schedule.id, stack_id=stack_id, position=position))
        else:
            item.position = position


@dataclass
class _Members:
    stack_ids: list[UUID]
    excluded: list[UUID]
    node_id: UUID | None
    destination_id: UUID | None


async def _not_second(db: AsyncSession, stacks: list[UUID], destination_id: UUID | None) -> None:
    if await members.second_there(db, stacks, destination_id):
        raise ScheduleError(
            "some of these stacks keep their second copies on this destination",
            status=422,
            code="is_second_destination",
        )


async def _members(db: AsyncSession, body: "Scope", own: UUID | None) -> _Members:
    """What a request asks a schedule to cover, checked."""
    listed = await _stacks(db, body.stack_ids)
    if body.destination_id is not None:
        dest = await db.get(Destination, body.destination_id)
        if dest is None or dest.role != DestinationRole.PRIMARY.value:
            raise ScheduleError("unknown destination", status=422, code="unknown_destination")
        if not dest.enabled:
            raise ScheduleError(
                "the destination is disabled", status=422, code="destination_disabled"
            )
    if body.node_id is None:
        await _not_second(db, listed, body.destination_id)
        return _Members(listed, [], None, body.destination_id)
    node = await db.get(Node, body.node_id)
    if node is None or node.deleted_at is not None:
        raise ScheduleError("unknown node", status=422, code="unknown_node")
    if body.destination_id is None:
        # Stacks that do not exist yet will join: they have no destination of their own.
        raise ScheduleError(
            "a schedule of a whole node needs a destination",
            status=422,
            code="destination_required",
        )
    excluded = await _stacks(db, body.excluded_stack_ids)
    present = await db.scalars(
        select(Stack.id)
        .where(
            Stack.node_id == node.id,
            Stack.deleted_at.is_(None),
            Stack.status == StackStatus.PRESENT.value,
        )
        .order_by(func.lower(Stack.name), Stack.id)
    )
    wanted = [s for s in dict.fromkeys([*listed, *present]) if s not in excluded]
    already = (
        set(await db.scalars(select(ScheduleItem.stack_id).where(ScheduleItem.schedule_id == own)))
        if own
        else set()
    )
    await _not_second(db, wanted, body.destination_id)
    flagged = await members.critical_stacks(db, wanted)
    if set(flagged) - set(body.confirmed_stack_ids) - already:
        raise ScheduleError(
            "stopping a reverse proxy or Portainer cuts other things off: confirm these stacks "
            "or leave them out",
            status=422,
            code="confirm_stacks",
        )
    return _Members(wanted, excluded, node.id, body.destination_id)


async def _write_members(db: AsyncSession, schedule: Schedule, found: _Members) -> None:
    await _replace_items(db, schedule, found.stack_ids)
    scope = await db.get(ScheduleScope, schedule.id)
    if scope is None:
        scope = ScheduleScope(schedule_id=schedule.id)
        db.add(scope)
    scope.node_id, scope.destination_id = found.node_id, found.destination_id
    await db.execute(delete(ScheduleExclusion).where(ScheduleExclusion.schedule_id == schedule.id))
    for stack_id in found.excluded:
        db.add(ScheduleExclusion(schedule_id=schedule.id, stack_id=stack_id, reason=members.CHOSEN))


async def _audit(
    db: AsyncSession,
    request: Request,
    user: User,
    action: str,
    target: str,
    **detail: Any,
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


# --- output -------------------------------------------------------------------------------


def _local(at: datetime | None, zone: str) -> str | None:
    if at is None:
        return None
    try:
        return at.astimezone(ZoneInfo(zone)).isoformat()
    except (ValueError, KeyError):
        return None


class LastRunOut(BaseModel):
    id: UUID
    status: str
    trigger: str
    planned_at: datetime
    finished_at: datetime | None


class ScheduleOut(BaseModel):
    id: UUID
    name: str
    enabled: bool
    time: str
    weekdays: list[int]
    time_zone: str
    item_count: int
    node_id: UUID | None
    node_name: str | None
    """Set when the schedule covers a whole node."""
    destination_id: UUID | None
    destination_name: str | None
    """Set when every copy goes to one destination instead of each stack's own."""
    next_run_at: datetime | None
    next_run_local: str | None
    last_run: LastRunOut | None
    ping_success_set: bool
    ping_success_hint: str | None
    ping_failure_set: bool
    ping_failure_hint: str | None
    created_at: datetime
    updated_at: datetime


async def _out(db: AsyncSession, schedule: Schedule, now: datetime) -> ScheduleOut:
    count = await db.scalar(
        select(func.count())
        .select_from(ScheduleItem)
        .where(ScheduleItem.schedule_id == schedule.id)
    )
    last = await db.scalar(
        select(ScheduleRun)
        .where(ScheduleRun.schedule_id == schedule.id)
        .order_by(ScheduleRun.planned_at.desc(), ScheduleRun.created_at.desc())
        .limit(1)
    )
    scope = await db.get(ScheduleScope, schedule.id)
    node = await db.get(Node, scope.node_id) if scope and scope.node_id else None
    dest_id = scope.destination_id if scope else None
    dest = await db.get(Destination, dest_id) if dest_id else None
    upcoming = next_run(schedule, now)
    return ScheduleOut(
        id=schedule.id,
        name=schedule.name,
        enabled=schedule.enabled,
        time=schedule.at_time,
        weekdays=list(schedule.weekdays),
        time_zone=schedule.time_zone,
        item_count=int(count or 0),
        node_id=node.id if node else None,
        node_name=node.name if node else None,
        destination_id=dest.id if dest else None,
        destination_name=dest.name if dest else None,
        next_run_at=upcoming,
        next_run_local=_local(upcoming, schedule.time_zone),
        last_run=(
            LastRunOut(
                id=last.id,
                status=last.status,
                trigger=last.trigger_kind,
                planned_at=last.planned_at,
                finished_at=last.finished_at,
            )
            if last
            else None
        ),
        ping_success_set=schedule.ping_success_url is not None,
        ping_success_hint=schedule.ping_success_hint,
        ping_failure_set=schedule.ping_failure_url is not None,
        ping_failure_hint=schedule.ping_failure_hint,
        created_at=schedule.created_at,
        updated_at=schedule.updated_at,
    )


class PreviewRun(BaseModel):
    at: datetime
    local: str
    shifted: bool
    """The time does not exist that day (clocks jump forward): it runs at the first valid
    minute after the gap."""
    repeated: bool
    """The time occurs twice that day (clocks go back): it runs once, at the first."""


def preview(times: ScheduleTimes, now: datetime, count: int = sm.PREVIEW_RUNS) -> list[PreviewRun]:
    zone = times.zone
    out: list[PreviewRun] = []
    at = now
    for _ in range(count):
        at = next_run_after(times, at)
        local = at.astimezone(zone)
        wall = local.replace(tzinfo=None)
        shifted = wall.time() != times.at
        second = datetime.combine(local.date(), times.at, tzinfo=zone).replace(fold=1)
        repeated = not shifted and second.astimezone(UTC) != at
        out.append(PreviewRun(at=at, local=local.isoformat(), shifted=shifted, repeated=repeated))
    return out


class ItemOut(BaseModel):
    position: int
    stack_id: UUID
    stack_name: str
    stack_kind: str
    stack_status: str
    node_id: UUID
    node_name: str | None


class WarningOut(BaseModel):
    code: str
    """``same_time_overlap``, ``no_destination``, ``node_not_connected``, ``stack_missing``,
    ``more_nodes_than_cap``."""
    stack_id: UUID | None = None
    stack_name: str | None = None
    node_id: UUID | None = None
    node_name: str | None = None
    other_schedule_id: UUID | None = None
    other_schedule_name: str | None = None
    count: int | None = None
    cap: int | None = None


class ExcludedOut(BaseModel):
    stack_id: UUID
    stack_name: str
    reason: str
    """``chosen`` by an administrator, or ``confirm``: found later and waiting for a yes."""


class ScheduleDetailOut(ScheduleOut):
    items: list[ItemOut]
    excluded: list[ExcludedOut]
    next_runs: list[PreviewRun]
    warnings: list[WarningOut]


async def _items(db: AsyncSession, schedule_id: UUID) -> list[tuple[ScheduleItem, Stack, Node]]:
    rows = await db.execute(
        select(ScheduleItem, Stack, Node)
        .join(Stack, Stack.id == ScheduleItem.stack_id)
        .join(Node, Node.id == Stack.node_id)
        .where(ScheduleItem.schedule_id == schedule_id)
        .order_by(ScheduleItem.position)
    )
    return [(i, s, n) for i, s, n in rows]


async def _warnings(
    db: AsyncSession,
    runtime: Runtime,
    schedule: Schedule,
    rows: list[tuple[ScheduleItem, Stack, Node]],
    now: datetime,
) -> list[WarningOut]:
    out: list[WarningOut] = []
    stack_ids = [s.id for _, s, _ in rows]
    mine = next_run(schedule, now)
    if mine is not None and stack_ids:
        others = await db.execute(
            select(ScheduleItem.stack_id, Schedule)
            .join(Schedule, Schedule.id == ScheduleItem.schedule_id)
            .where(
                ScheduleItem.stack_id.in_(stack_ids),
                Schedule.id != schedule.id,
                Schedule.enabled.is_(True),
                Schedule.deleted_at.is_(None),
            )
        )
        names = {s.id: s.name for _, s, _ in rows}
        for stack_id, other in others:
            if next_run(other, now) == mine:
                out.append(
                    WarningOut(
                        code="same_time_overlap",
                        stack_id=stack_id,
                        stack_name=names.get(stack_id),
                        other_schedule_id=other.id,
                        other_schedule_name=other.name,
                    )
                )
    scope = await db.get(ScheduleScope, schedule.id)
    with_destination = (
        set(stack_ids)
        if scope is not None and scope.destination_id is not None
        else set(
            await db.scalars(
                select(StackDestination.stack_id).where(StackDestination.stack_id.in_(stack_ids))
            )
        )
    )
    nodes: dict[UUID, Node] = {}
    for _, stack, node in rows:
        nodes[node.id] = node
        if stack.status != StackStatus.PRESENT.value:
            out.append(WarningOut(code="stack_missing", stack_id=stack.id, stack_name=stack.name))
        if stack.id not in with_destination:
            out.append(WarningOut(code="no_destination", stack_id=stack.id, stack_name=stack.name))
    for node in nodes.values():
        if not runtime.channels.reachable(node.id, now):
            out.append(WarningOut(code="node_not_connected", node_id=node.id, node_name=node.name))
    cap = await settings_store.get(db, sm.MAX_PARALLEL_NODES)
    if len(nodes) > cap:
        out.append(WarningOut(code="more_nodes_than_cap", count=len(nodes), cap=cap))
    return out


async def _detail(db: AsyncSession, runtime: Runtime, schedule: Schedule) -> ScheduleDetailOut:
    now = utcnow()
    base = await _out(db, schedule, now)
    rows = await _items(db, schedule.id)
    try:
        upcoming = preview(times_of(schedule), now)
    except ValueError:
        upcoming = []
    return ScheduleDetailOut(
        **base.model_dump(),
        items=[
            ItemOut(
                position=i.position,
                stack_id=s.id,
                stack_name=s.name,
                stack_kind=s.kind,
                stack_status=s.status,
                node_id=n.id,
                node_name=n.name,
            )
            for i, s, n in rows
        ],
        excluded=[
            ExcludedOut(stack_id=stack.id, stack_name=stack.name, reason=reason)
            for stack, reason in await db.execute(
                select(Stack, ScheduleExclusion.reason)
                .join(ScheduleExclusion, ScheduleExclusion.stack_id == Stack.id)
                .where(ScheduleExclusion.schedule_id == schedule.id, Stack.deleted_at.is_(None))
                .order_by(func.lower(Stack.name), Stack.id)
            )
        ],
        next_runs=upcoming,
        warnings=await _warnings(db, runtime, schedule, rows, now),
    )


# --- rounds -------------------------------------------------------------------------------

PingUrl = Annotated[str, Field(max_length=4096)]
StackIds = Annotated[list[UUID], Field(max_length=10_000)]


class Scope(Input):
    """The stacks of a schedule, in order. With ``node_id``, every stack of that node except the
    excluded ones, the ones found later included."""

    stack_ids: StackIds = Field(default_factory=list)
    node_id: UUID | None = None
    destination_id: UUID | None = None
    """One destination for every copy; None: the destination of each stack."""
    excluded_stack_ids: StackIds = Field(default_factory=list)
    confirmed_stack_ids: StackIds = Field(default_factory=list)
    """Reverse proxies and Portainer that may be stopped (``critical`` in the candidates)."""


class ScheduleIn(Scope):
    name: Annotated[str, Field(max_length=200)]
    time: Annotated[str, Field(max_length=16)]
    weekdays: Annotated[list[Any], Field(max_length=32)]
    time_zone: Annotated[str | None, Field(max_length=128)] = None
    enabled: bool = True
    ping_success_url: PingUrl | None = None
    ping_failure_url: PingUrl | None = None


class SchedulePatch(Input):
    name: Annotated[str | None, Field(max_length=200)] = None
    time: Annotated[str | None, Field(max_length=16)] = None
    weekdays: Annotated[list[Any] | None, Field(max_length=32)] = None
    time_zone: Annotated[str | None, Field(max_length=128)] = None
    enabled: bool | None = None
    ping_success_url: PingUrl | None = None
    ping_failure_url: PingUrl | None = None
    """Omitted keeps the stored URL, ``null`` removes it, a value replaces it."""


class ItemsIn(Scope):
    stack_ids: StackIds


class CandidateOut(BaseModel):
    stack_id: UUID
    stack_name: str
    node_id: UUID
    node_name: str
    destination_id: UUID | None
    destination_name: str | None
    critical: str | None
    """``portainer`` or ``proxy``: stopping it cuts other things off."""


class DeleteIn(Input):
    name: Annotated[str, Field(min_length=1, max_length=200)]
    """The round name, typed again."""


@router.get("/schedules")
async def list_schedules(_user: CurrentUser, db: Db) -> list[ScheduleOut]:
    now = utcnow()
    rows = await db.scalars(
        select(Schedule).where(Schedule.deleted_at.is_(None)).order_by(func.lower(Schedule.name))
    )
    return [await _out(db, s, now) for s in rows]


@router.get("/schedules/preview")
async def preview_schedule(
    _admin: AdminUser,
    db: Db,
    time_: Annotated[str, Query(alias="time", max_length=16)],
    weekdays: Annotated[list[int], Query(max_length=32)],
    time_zone: Annotated[str | None, Query(max_length=128)] = None,
) -> list[PreviewRun]:
    at = _time(time_)
    days = _weekdays(list(weekdays))
    zone = await _zone(db, time_zone)
    return preview(ScheduleTimes.parse(at, days, zone), utcnow())


class SettingsOut(BaseModel):
    max_parallel_nodes: int
    queue_wait_minutes: int
    installation_time_zone: str


class SettingsIn(Input):
    max_parallel_nodes: Annotated[int | None, Field(ge=1, le=2)] = None
    queue_wait_minutes: Annotated[int | None, Field(ge=5, le=720)] = None


async def _settings(db: AsyncSession) -> SettingsOut:
    return SettingsOut(
        max_parallel_nodes=await settings_store.get(db, sm.MAX_PARALLEL_NODES),
        queue_wait_minutes=await settings_store.get(db, sm.QUEUE_WAIT_MINUTES),
        installation_time_zone=await settings_store.get(db, settings_store.TIMEZONE),
    )


@router.get("/schedules/candidates")
async def schedule_candidates(_admin: AdminUser, db: Db) -> list[CandidateOut]:
    """Every stack a schedule can hold, with what the editor must say about it."""
    rows = list(
        await db.execute(
            select(Stack, Node, Destination)
            .join(Node, Node.id == Stack.node_id)
            .outerjoin(StackDestination, StackDestination.stack_id == Stack.id)
            .outerjoin(Destination, Destination.id == StackDestination.destination_id)
            .where(
                Stack.deleted_at.is_(None),
                Stack.status == StackStatus.PRESENT.value,
                Node.deleted_at.is_(None),
            )
            .order_by(func.lower(Node.name), func.lower(Stack.name), Stack.id)
        )
    )
    flagged = await members.critical_stacks(db, [s.id for s, _, _ in rows])
    return [
        CandidateOut(
            stack_id=s.id,
            stack_name=s.name,
            node_id=n.id,
            node_name=n.name,
            destination_id=d.id if d else None,
            destination_name=d.name if d else None,
            critical=flagged.get(s.id),
        )
        for s, n, d in rows
    ]


@router.get("/schedules/settings")
async def get_settings(_user: CurrentUser, db: Db) -> SettingsOut:
    return await _settings(db)


@router.patch("/schedules/settings")
async def update_settings(
    body: SettingsIn, request: Request, admin: AdminUser, db: Db
) -> SettingsOut:
    changed: dict[str, int] = {}
    if body.max_parallel_nodes is not None:
        await settings_store.set_value(db, sm.MAX_PARALLEL_NODES, body.max_parallel_nodes)
        changed["max_parallel_nodes"] = body.max_parallel_nodes
    if body.queue_wait_minutes is not None:
        await settings_store.set_value(db, sm.QUEUE_WAIT_MINUTES, body.queue_wait_minutes)
        changed["queue_wait_minutes"] = body.queue_wait_minutes
    await _audit(db, request, admin, "schedule.settings_update", "schedules", **changed)
    await db.commit()
    return await _settings(db)


@router.post("/schedules", status_code=status.HTTP_201_CREATED)
async def create_schedule(
    body: ScheduleIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> ScheduleDetailOut:
    name = _name(body.name)
    at = _time(body.time)
    days = _weekdays(body.weekdays)
    zone = await _zone(db, body.time_zone)
    urls = {c: _ping(getattr(body, c)) for c in PING_COLUMNS if getattr(body, c) is not None}
    found = await _members(db, body, None)
    if body.enabled and not found.stack_ids:
        raise ScheduleError("add at least one stack", status=422, code="empty_schedule")
    await _name_free(db, name)
    now = utcnow()
    schedule = Schedule(
        name=name,
        enabled=body.enabled,
        at_time=at,
        weekdays=days,
        time_zone=zone,
        active_since=now,
        created_by=str(admin.id),
        updated_at=now,
        created_at=now,
    )
    for column, url in urls.items():
        _set_ping(keys, schedule, column, url)
    schedule.next_run_at = next_run(schedule, now)
    db.add(schedule)
    await _write_named(db, name, None, flush=True)
    await _write_members(db, schedule, found)
    await _audit(
        db,
        request,
        admin,
        "schedule.create",
        f"schedule:{schedule.id}",
        name=name,
        stacks=len(found.stack_ids),
        enabled=body.enabled,
    )
    await db.commit()
    _wake(runtime)
    return await _detail(db, runtime, schedule)


@router.get("/schedules/{schedule_id}")
async def get_schedule(
    schedule_id: UUID, _user: CurrentUser, db: Db, runtime: RuntimeDep
) -> ScheduleDetailOut:
    return await _detail(db, runtime, await _schedule(db, schedule_id))


@router.patch("/schedules/{schedule_id}")
async def update_schedule(
    schedule_id: UUID,
    body: SchedulePatch,
    request: Request,
    admin: AdminUser,
    db: Db,
    keys: Keys,
    runtime: RuntimeDep,
) -> ScheduleDetailOut:
    schedule = await _schedule(db, schedule_id)
    given = body.model_fields_set
    changed: list[str] = []
    timing = False
    if "name" in given and body.name is not None:
        name = _name(body.name)
        if name != schedule.name:
            await _name_free(db, name, schedule.id)
            schedule.name = name
            await _write_named(db, name, schedule.id, flush=True)
            changed.append("name")
    if "time" in given and body.time is not None:
        at = _time(body.time)
        if at != schedule.at_time:
            schedule.at_time, timing = at, True
            changed.append("time")
    if "weekdays" in given and body.weekdays is not None:
        days = _weekdays(body.weekdays)
        if days != list(schedule.weekdays):
            schedule.weekdays, timing = days, True
            changed.append("weekdays")
    if "time_zone" in given:
        zone = await _zone(db, body.time_zone)
        if zone != schedule.time_zone:
            schedule.time_zone, timing = zone, True
            changed.append("time_zone")
    for column in PING_COLUMNS:
        if column in given:
            url = getattr(body, column)
            _set_ping(keys, schedule, column, None if url is None else _ping(url))
            changed.append(column)
    now = utcnow()
    if "enabled" in given and body.enabled is not None and body.enabled != schedule.enabled:
        if body.enabled:
            count = await db.scalar(
                select(func.count())
                .select_from(ScheduleItem)
                .where(ScheduleItem.schedule_id == schedule.id)
            )
            if not count:
                raise ScheduleError("add at least one stack", status=422, code="empty_schedule")
            timing = True
        schedule.enabled = body.enabled
        changed.append("enabled")
    if timing:
        schedule.active_since = now
    schedule.updated_at = now
    schedule.next_run_at = next_run(schedule, now)
    await _audit(db, request, admin, "schedule.update", f"schedule:{schedule.id}", changed=changed)
    await db.commit()
    _wake(runtime)
    return await _detail(db, runtime, schedule)


@router.put("/schedules/{schedule_id}/items")
async def replace_items(
    schedule_id: UUID,
    body: ItemsIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    runtime: RuntimeDep,
) -> ScheduleDetailOut:
    schedule = await _schedule(db, schedule_id)
    found = await _members(db, body, schedule.id)
    if schedule.enabled and not found.stack_ids:
        raise ScheduleError("add at least one stack", status=422, code="empty_schedule")
    await _write_members(db, schedule, found)
    schedule.updated_at = utcnow()
    await _audit(
        db,
        request,
        admin,
        "schedule.items_update",
        f"schedule:{schedule.id}",
        stacks=len(found.stack_ids),
    )
    await db.commit()
    return await _detail(db, runtime, schedule)


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(
    schedule_id: UUID,
    body: DeleteIn,
    request: Request,
    admin: AdminUser,
    db: Db,
    runtime: RuntimeDep,
) -> dict[str, str]:
    """Soft delete; a run in progress goes on only with what is already sent."""
    schedule = await _schedule(db, schedule_id)
    if body.name != schedule.name:
        raise ScheduleError(
            "type the round name exactly to confirm", status=422, code="name_mismatch"
        )
    now = utcnow()
    schedule.deleted_at = now
    schedule.updated_at = now
    schedule.next_run_at = None
    # A deleted round never pings again (a run still closing calls nothing) and its sealed
    # URLs do not stay in the database or the catalog copies.
    for column in PING_COLUMNS:
        setattr(schedule, column, None)
        setattr(schedule, column.replace("_url", "_hint"), None)
    # Its node and destination no longer depend on it.
    await db.execute(delete(ScheduleScope).where(ScheduleScope.schedule_id == schedule.id))
    await _audit(
        db, request, admin, "schedule.delete", f"schedule:{schedule.id}", name=schedule.name
    )
    await db.commit()
    _wake(runtime)
    return {"id": str(schedule.id), "name": schedule.name}


class RunStarted(BaseModel):
    run_id: UUID


@router.post("/schedules/{schedule_id}/run", status_code=status.HTTP_202_ACCEPTED)
async def run_now(
    schedule_id: UUID, request: Request, admin: AdminUser, db: Db, service: Service
) -> RunStarted:
    actor = admin.id
    await _schedule(db, schedule_id)
    await db.commit()
    run_id = await service.run_now(schedule_id, str(actor))
    await _audit(
        db, request, admin, "schedule_run.request", f"schedule:{schedule_id}", run=str(run_id)
    )
    await db.commit()
    return RunStarted(run_id=run_id)


# --- runs ---------------------------------------------------------------------------------


class RunOut(BaseModel):
    id: UUID
    schedule_id: UUID
    schedule_name: str
    trigger: str
    planned_at: datetime
    planned_local: str | None
    time_zone: str
    started_at: datetime | None
    finished_at: datetime | None
    duration_s: int | None
    status: str
    reason: str | None
    requested_by: str
    requested_by_name: str | None
    succeeded: int
    failed: int
    skipped: int
    cancelled: int
    unknown: int
    ping_kind: str | None
    ping_status: str
    ping_error: str | None
    ping_attempts: int
    ping_at: datetime | None
    cancel_requested_at: datetime | None
    interrupted_at: datetime | None


class LaneOut(BaseModel):
    id: UUID
    node_id: UUID
    node_name: str
    position: int
    state: str
    started_at: datetime | None
    finished_at: datetime | None


class RunItemOut(BaseModel):
    id: UUID
    lane_id: UUID | None
    position: int
    stack_id: UUID | None
    stack_name: str
    state: str
    reason: str | None
    operation_id: UUID | None
    first_operation_id: UUID | None
    handed_over_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    duration_s: int | None
    downtime_s: int | None
    complete: bool | None
    late: bool


class RunDetailOut(RunOut):
    lanes: list[LaneOut]
    items: list[RunItemOut]


async def _run_out(db: AsyncSession, run: ScheduleRun, schedules: dict[UUID, Schedule]) -> RunOut:
    schedule = schedules.get(run.schedule_id) or await db.get(Schedule, run.schedule_id)
    if schedule is not None:
        schedules[schedule.id] = schedule
    zone = schedule.time_zone if schedule else "UTC"
    requester = None
    if run.requested_by != audit.SYSTEM:
        try:
            user = await db.get(User, UUID(run.requested_by))
        except ValueError:
            user = None
        requester = user.username if user else None
    duration = None
    if run.started_at is not None and run.finished_at is not None:
        duration = max(0, round((run.finished_at - run.started_at).total_seconds()))
    return RunOut(
        id=run.id,
        schedule_id=run.schedule_id,
        schedule_name=schedule.name if schedule else "",
        trigger=run.trigger_kind,
        planned_at=run.planned_at,
        planned_local=_local(run.planned_at, zone),
        time_zone=zone,
        started_at=run.started_at,
        finished_at=run.finished_at,
        duration_s=duration,
        status=run.status,
        reason=run.reason,
        requested_by=run.requested_by,
        requested_by_name=requester,
        succeeded=run.count_succeeded,
        failed=run.count_failed,
        skipped=run.count_skipped,
        cancelled=run.count_cancelled,
        unknown=run.count_unknown,
        ping_kind=run.ping_kind,
        ping_status=run.ping_status,
        ping_error=run.ping_error,
        ping_attempts=run.ping_attempts,
        ping_at=run.ping_at,
        cancel_requested_at=run.cancel_requested_at,
        interrupted_at=run.interrupted_at,
    )


async def _runs(
    db: AsyncSession, schedule_id: UUID | None, before: datetime | None, limit: int
) -> list[RunOut]:
    query = select(ScheduleRun)
    if schedule_id is not None:
        query = query.where(ScheduleRun.schedule_id == schedule_id)
    if before is not None:
        query = query.where(ScheduleRun.planned_at < before)
    rows = await db.scalars(
        query.order_by(ScheduleRun.planned_at.desc(), ScheduleRun.created_at.desc()).limit(limit)
    )
    cache: dict[UUID, Schedule] = {}
    return [await _run_out(db, r, cache) for r in rows]


@router.get("/schedules/{schedule_id}/runs")
async def list_schedule_runs(
    schedule_id: UUID,
    _user: CurrentUser,
    db: Db,
    before: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RunOut]:
    schedule = await db.get(Schedule, schedule_id)
    if schedule is None:
        raise ScheduleError("round not found", status=404, code="not_found")
    return await _runs(db, schedule_id, before, limit)


@router.get("/schedule-runs")
async def list_runs(
    _user: CurrentUser,
    db: Db,
    before: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[RunOut]:
    return await _runs(db, None, before, limit)


@router.get("/schedule-runs/{run_id}")
async def get_run(run_id: UUID, _user: CurrentUser, db: Db) -> RunDetailOut:
    run = await db.get(ScheduleRun, run_id)
    if run is None:
        raise ScheduleError("run not found", status=404, code="not_found")
    base = await _run_out(db, run, {})
    lanes = await db.scalars(
        select(ScheduleRunLane)
        .where(ScheduleRunLane.run_id == run_id)
        .order_by(ScheduleRunLane.position)
    )
    items = await db.scalars(
        select(ScheduleRunItem)
        .where(ScheduleRunItem.run_id == run_id)
        .order_by(ScheduleRunItem.position)
    )
    return RunDetailOut(
        **base.model_dump(),
        lanes=[
            LaneOut(
                id=lane.id,
                node_id=lane.node_id,
                node_name=lane.node_name,
                position=lane.position,
                state=lane.state,
                started_at=lane.started_at,
                finished_at=lane.finished_at,
            )
            for lane in lanes
        ],
        items=[
            RunItemOut(
                id=i.id,
                lane_id=i.lane_id,
                position=i.position,
                stack_id=i.stack_id,
                stack_name=i.stack_name,
                state=i.state,
                reason=i.reason,
                operation_id=i.operation_id,
                first_operation_id=i.first_operation_id,
                handed_over_at=i.handed_over_at,
                started_at=i.started_at,
                finished_at=i.finished_at,
                duration_s=i.duration_s,
                downtime_s=i.downtime_s,
                complete=i.complete,
                late=i.late,
            )
            for i in items
        ],
    )


@router.post("/schedule-runs/{run_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
async def cancel_run(
    run_id: UUID, request: Request, admin: AdminUser, db: Db, service: Service
) -> dict[str, str]:
    run = await db.get(ScheduleRun, run_id)
    if run is None:
        raise ScheduleError("run not found", status=404, code="not_found")
    schedule_id = run.schedule_id
    await db.commit()
    await service.cancel_run(run_id)
    await _audit(
        db, request, admin, "schedule_run.cancel", f"schedule:{schedule_id}", run=str(run_id)
    )
    await db.commit()
    return {"id": str(run_id), "status": RunStatus.RUNNING.value}


# --- stack page ---------------------------------------------------------------------------


class StackScheduleOut(BaseModel):
    id: UUID
    name: str
    enabled: bool
    time: str
    weekdays: list[int]
    time_zone: str
    position: int
    next_run_at: datetime | None
    next_run_local: str | None


@router.get("/stacks/{stack_id}/schedules")
async def stack_schedules(stack_id: UUID, _user: CurrentUser, db: Db) -> list[StackScheduleOut]:
    stack = await db.get(Stack, stack_id)
    if stack is None or stack.deleted_at is not None:
        raise ScheduleError("stack not found", status=404, code="not_found")
    now = utcnow()
    rows = await db.execute(
        select(Schedule, ScheduleItem.position)
        .join(ScheduleItem, ScheduleItem.schedule_id == Schedule.id)
        .where(ScheduleItem.stack_id == stack_id, Schedule.deleted_at.is_(None))
        .order_by(func.lower(Schedule.name))
    )
    out = []
    for schedule, position in rows:
        upcoming = next_run(schedule, now)
        out.append(
            StackScheduleOut(
                id=schedule.id,
                name=schedule.name,
                enabled=schedule.enabled,
                time=schedule.at_time,
                weekdays=list(schedule.weekdays),
                time_zone=schedule.time_zone,
                position=position,
                next_run_at=upcoming,
                next_run_local=_local(upcoming, schedule.time_zone),
            )
        )
    return out


__all__ = ["preview", "router"]
