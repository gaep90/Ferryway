"""Which stacks a schedule backs up when it covers a whole node.

The stacks are ordinary ``schedule_items``: everything that reads a schedule stays the same. What
a node schedule adds is that a stack found on the node, which it neither holds nor leaves out,
joins it by itself (:func:`join`), with a notice: a new one, one that is back, one that a
migration or a restore brought there. Two kinds of stack are never added without a yes, because
stopping them cuts something else off while the copy is made: Portainer, and a reverse proxy
(:func:`critical`). Ferryway's own containers are not in the inventory at all.
"""

from collections.abc import Iterable
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts
from ferryway_central.db.models import Component, ComponentKind, Node, Stack
from ferryway_central.db.models_schedules import (
    Schedule,
    ScheduleExclusion,
    ScheduleItem,
    ScheduleScope,
)
from ferryway_central.db.models_seconds import StackSecondDestination

PORTAINER = "portainer"
PROXY = "proxy"
CHOSEN = "chosen"
"""Exclusion reason: the administrator left the stack out."""
CONFIRM = "confirm"
"""Exclusion reason: a stack found later that waits for a yes: a critical one, or one that keeps
its second copies on the schedule's destination."""
SECOND = "second_destination"

WEB_PORTS = {80, 443}
_PROXY_IMAGES = {
    "traefik",
    "haproxy",
    "nginx-proxy",
    "nginx-proxy-manager",
    "swag",
    "caddy-docker-proxy",
}


def _repository(image_ref: str) -> list[str]:
    """``registry/portainer/portainer-ce:2`` -> ``["registry", "portainer", "portainer-ce"]``."""
    path = image_ref.split("@", 1)[0].split("/")
    path[-1] = path[-1].split(":", 1)[0]
    return [p.lower() for p in path]


def critical(containers: Iterable[dict[str, Any]]) -> str | None:
    """Why stopping these containers may cut other things off, or None."""
    found = None
    for c in containers:
        path = _repository(str(c.get("image_ref") or ""))
        if "portainer" in path[:-1] or path[-1].startswith("portainer"):
            return PORTAINER
        published = {
            int(p.get("host_port") or 0)
            for p in c.get("ports") or []
            if p.get("protocol", "tcp") == "tcp"
            and not str(p.get("host_ip") or "").startswith("127.")
        }
        if path[-1] in _PROXY_IMAGES or published & WEB_PORTS:
            found = PROXY
    return found


async def critical_stacks(db: AsyncSession, stack_ids: Iterable[UUID]) -> dict[UUID, str]:
    containers: dict[UUID, list[dict[str, Any]]] = {}
    for stack_id, summary in await db.execute(
        select(Component.stack_id, Component.summary).where(
            Component.stack_id.in_(list(stack_ids)),
            Component.kind == ComponentKind.CONTAINER.value,
            Component.present.is_(True),
        )
    ):
        containers.setdefault(stack_id, []).append(summary or {})
    return {s: why for s, cs in containers.items() if (why := critical(cs)) is not None}


async def scheduled_destinations(db: AsyncSession, stack_id: UUID) -> set[UUID]:
    """The destinations a schedule holding the stack sends its copies to."""
    found = await db.scalars(
        select(ScheduleScope.destination_id)
        .join(Schedule, Schedule.id == ScheduleScope.schedule_id)
        .join(ScheduleItem, ScheduleItem.schedule_id == Schedule.id)
        .where(
            ScheduleItem.stack_id == stack_id,
            Schedule.deleted_at.is_(None),
            ScheduleScope.destination_id.is_not(None),
        )
    )
    return {d for d in found if d is not None}


async def second_there(
    db: AsyncSession, stack_ids: Iterable[UUID], destination_id: UUID | None
) -> set[UUID]:
    """The stacks whose second destination is ``destination_id``: a schedule that sends there
    would leave them with one copy instead of two."""
    if destination_id is None:
        return set()
    return set(
        await db.scalars(
            select(StackSecondDestination.stack_id).where(
                StackSecondDestination.stack_id.in_(list(stack_ids)),
                StackSecondDestination.destination_id == destination_id,
            )
        )
    )


async def join(db: AsyncSession, node_id: UUID, stacks: list[Stack], now: datetime) -> None:
    """``stacks`` are running on the node: those its schedules do not know yet join them. One
    that came from another node leaves the schedule of that node, or it would be backed up
    twice; it stays there when nothing takes it here. The caller commits."""
    if not stacks:
        return
    schedules = list(
        await db.execute(
            select(Schedule, ScheduleScope.destination_id)
            .join(ScheduleScope, ScheduleScope.schedule_id == Schedule.id)
            .where(ScheduleScope.node_id == node_id, Schedule.deleted_at.is_(None))
            .order_by(Schedule.created_at, Schedule.id)
        )
    )
    if not schedules:
        return
    ids = [s.id for s in stacks]
    known: set[tuple[UUID, UUID]] = set()
    for table in (ScheduleItem, ScheduleExclusion):
        for schedule_id, stack_id in await db.execute(
            select(table.schedule_id, table.stack_id).where(
                table.schedule_id.in_([s.id for s, _ in schedules]), table.stack_id.in_(ids)
            )
        ):
            known.add((schedule_id, stack_id))
    if len(known) == len(schedules) * len(stacks):
        return
    node = await db.get(Node, node_id)
    assert node is not None
    flagged = await critical_stacks(db, ids)
    joined: set[UUID] = set()
    for schedule, destination_id in schedules:
        arrived = [s for s in stacks if (schedule.id, s.id) not in known]
        if not arrived:
            continue
        second = await second_there(db, [s.id for s in arrived], destination_id)
        position = await db.scalar(
            select(func.max(ScheduleItem.position)).where(ScheduleItem.schedule_id == schedule.id)
        )
        position = -1 if position is None else position
        for stack in arrived:
            why = SECOND if stack.id in second else flagged.get(stack.id)
            if why is not None:
                db.add(
                    ScheduleExclusion(schedule_id=schedule.id, stack_id=stack.id, reason=CONFIRM)
                )
                await alerts.stack_needs_choice(db, stack, node, schedule.name, why)
                continue
            position += 1
            db.add(ScheduleItem(schedule_id=schedule.id, stack_id=stack.id, position=position))
            joined.add(stack.id)
            await alerts.stack_scheduled(db, stack, node, schedule.name)
        schedule.updated_at = now
    if joined:
        elsewhere = select(ScheduleScope.schedule_id).where(
            ScheduleScope.node_id.is_not(None), ScheduleScope.node_id != node_id
        )
        await db.execute(
            delete(ScheduleItem)
            .where(ScheduleItem.stack_id.in_(joined), ScheduleItem.schedule_id.in_(elsewhere))
            .execution_options(synchronize_session=False)
        )
    await db.flush()
