"""What a migration asks again before a step that cannot be taken back: that the old stack is
still stopped before the new one is created, and that the volumes and folders of the stack are
those the pre-copy prepared. Functions over the service's stores; nothing is changed on a node.
"""

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Component, ComponentKind, Operation
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.migration import plan as mp
from ferryway_central.restores import model as rm

if TYPE_CHECKING:
    from ferryway_central.migration.service import MigrationService


async def items_now(db: AsyncSession, mig: StackMigration) -> list[dict[str, Any]]:
    """The volumes and folders the stack has now, with the sizes already known. While the old
    node shows no container of the stack the noted ones stay: nothing says what it has."""
    comps = list(await db.scalars(select(Component).where(Component.stack_id == mig.stack_id)))
    if not any(c.present and c.kind == ComponentKind.CONTAINER.value for c in comps):
        return list(mig.items)
    return mp.keep_sizes(mp.items_of(comps)[0], mig.items)


async def old_stack_problem(
    svc: "MigrationService", mid: UUID, *, wait: timedelta, must_answer: bool = True
) -> str | None:
    """Why the new stack must not be created (or take the identity) now, or None: the old one
    runs again (someone started it: Portainer, by hand), it has a volume or folder that was not
    copied, or its node does not answer within ``wait`` (accepted without ``must_answer``)."""
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        origin, key = mig.origin_node_id, mig.expected_key or ""
    loop = asyncio.get_running_loop()
    until = loop.time() + wait.total_seconds()
    while not await svc._fresh_inventory(origin, timedelta(seconds=max(1.0, until - loop.time()))):
        if loop.time() >= until:
            return "origin_unreachable" if must_answer else None
        svc.stop_if_closing()
        await asyncio.sleep(0.5)
    async with svc.runtime.session_factory() as db:
        if mp.runs(await svc._inventory(db, origin), {key}):
            return "old_stack_running"
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        if mp.added_items(await items_now(db, mig), mp.item_keys(mig.items)):
            return "items_changed"
    return None


async def earlier_stop(
    db: AsyncSession, parent_id: UUID, node_id: UUID, but: UUID | None = None
) -> Operation | None:
    """The last stop this stretch sent to the node (other than ``but``): the stack may be held
    stopped there whatever was recorded."""
    query = select(Operation).where(
        Operation.parent_id == parent_id,
        Operation.type == rm.TYPE_STACK_STOP,
        Operation.node_id == node_id,
        Operation.sent_at.is_not(None),
    )
    if but is not None:
        query = query.where(Operation.id != but)
    row: Operation | None = await db.scalar(query.order_by(Operation.created_at.desc()).limit(1))
    return row


async def created_nothing(svc: "MigrationService", child: Operation) -> bool:
    """No recreate of the child's stretch may have made anything on the new node. One alone
    proves nothing: "the stack exists" is what the second one is told of the first one's."""
    async with svc.runtime.session_factory() as db:
        children = list(
            await db.scalars(
                select(Operation).where(
                    Operation.parent_id == child.parent_id,
                    Operation.type == rm.TYPE_STACK_RECREATE,
                )
            )
        )
    return not any(svc._recreate_created(c) for c in children)


__all__ = ["created_nothing", "earlier_stop", "items_now", "old_stack_problem"]
