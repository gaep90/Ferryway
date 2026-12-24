"""Notice for a stack whose Portainer record sits on a node the stack left (phase 2 Portainer
design, 2.3).

A Portainer restored from an old copy of its configuration has its stacks where they were then.
A stack moved since runs on another node: a "Start" or a Git update from the old record would run
it twice. The matching run, which reads the stacks of every linked environment, raises one alert
per stack and old node, and closes it once the record is gone.

Not told while Ferryway itself has the two sides open: a migration not closed yet, or a left-over
of a restore or a migration already shown on the stack's page."""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Node, PortainerInstance, Stack, StackStatus
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_migration import FINAL_STATES, StackMigration
from ferryway_central.db.models_restore import StackKeyClaim, StackNodeHistory
from ferryway_central.notify.events import EventId
from ferryway_central.notify.service import GONE, SYSTEM
from ferryway_central.portainer.client import STACK_TYPE_COMPOSE, PortainerStack
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)


def _project(stack: Stack) -> str:
    return (stack.key.split(":", 1)[1] if ":" in stack.key else stack.name).lower()


async def _found(
    db: AsyncSession, node_id: UUID, records: dict[str, PortainerStack]
) -> dict[str, tuple[Stack, PortainerStack]]:
    """By alert key: the stacks that left the node and have a record of their name there."""
    moved = select(StackNodeHistory.stack_id).where(StackNodeHistory.from_node_id == node_id)
    left = list(
        await db.scalars(
            select(Stack).where(
                Stack.deleted_at.is_(None), Stack.node_id != node_id, Stack.id.in_(moved)
            )
        )
    )
    left = [s for s in left if _project(s) in records]
    if not left:
        return {}
    ids = [s.id for s in left]
    open_ = set(
        await db.scalars(
            select(StackMigration.stack_id).where(
                StackMigration.stack_id.in_(ids), StackMigration.state.not_in(FINAL_STATES)
            )
        )
    )
    open_ |= set(
        await db.scalars(
            select(StackKeyClaim.stack_id).where(
                StackKeyClaim.stack_id.in_(ids),
                StackKeyClaim.node_id == node_id,
                StackKeyClaim.closed_at.is_(None),
            )
        )
    )
    # Another stack of that name was started there since: the record is that one's.
    own = {
        _project(s)
        for s in await db.scalars(
            select(Stack).where(
                Stack.node_id == node_id,
                Stack.deleted_at.is_(None),
                Stack.status == StackStatus.PRESENT.value,
            )
        )
    }
    return {
        alerts.portainer_elsewhere_key(s.id, node_id): (s, records[_project(s)])
        for s in left
        if s.id not in open_ and _project(s) not in own
    }


async def _closed_by_hand(db: AsyncSession, key: str, record: int) -> bool:
    """An administrator closed the notice of this very record: not told again."""
    last = await db.scalar(
        select(Alert)
        .where(Alert.event == EventId.PORTAINER_STACK_ELSEWHERE.value, Alert.key == key)
        .order_by(Alert.id.desc())
        .limit(1)
    )
    return (
        last is not None
        and last.closed_by not in (None, SYSTEM, GONE)
        and (last.params or {}).get("portainer_stack_id") == record
    )


async def check(runtime: Runtime, node_id: UUID, stacks: list[PortainerStack]) -> None:
    """``stacks``: what Portainer has on the node's environment."""
    records = {s.name.lower(): s for s in stacks if s.type == STACK_TYPE_COMPOSE}
    async with read_session(runtime.session_factory) as db:
        found = await _found(db, node_id, records)
        was = await alerts.portainer_elsewhere_open(db)
    ended = {key for key, on in was.items() if on == node_id} - found.keys()
    if not (ended or found.keys() - was.keys()):
        return
    async with runtime.session_factory() as db:
        found = await _found(db, node_id, records)
        node = await db.get(Node, node_id)
        instance = (
            await db.get(PortainerInstance, node.portainer_instance_id)
            if node is not None and node.portainer_instance_id is not None
            else None
        )
        for key, (stack, record) in found.items():
            if key in was or node is None or instance is None:
                continue
            if await _closed_by_hand(db, key, record.id):
                continue
            await alerts.portainer_stack_elsewhere(db, stack, node, instance.name, record.id)
        for key in ended - found.keys():
            await alerts.portainer_stack_not_elsewhere(db, key)
        await db.commit()


async def forget_nodes(runtime: Runtime, linked: set[UUID]) -> None:
    """Close the notices about nodes Portainer is no longer linked to."""
    async with read_session(runtime.session_factory) as db:
        told = await alerts.portainer_elsewhere_open(db)
    gone = [key for key, on in told.items() if on not in linked]
    if gone:
        async with runtime.session_factory() as db:
            for key in gone:
                await alerts.portainer_stack_not_elsewhere(db, key, gone=True)
            await db.commit()
