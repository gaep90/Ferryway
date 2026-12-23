""" "Back to the old node" (docs/dev/phase2-design.md, "Back to the old node, with its data"):
the steps of ``migration.return``, its way back, and the start on the new node by an
administrator. Functions of :class:`~ferryway_central.migration.service.MigrationService`, which
runs them as it runs the other stretches.

The new node is stopped first, its data are copied cold and written over the old ones, then the
stack's identity moves and the old node starts it. The stack runs on one node at most at every
point: the new one is held from its stop on, and a claim is open on the node the stack is not on.
A failure before the old node could start anything undoes the return: the new node starts again
from its own volumes, which nobody touched.

Bag (``stack_migrations.result``), kept from one stretch to the next:

- ``return_stop``: the stop that holds the stack on the new node (also a possible hold);
- ``return_state``: what that stop found (containers, policies, time). The columns of the same
  name are those of the switch's stop on the old node and are never overwritten here;
- ``return_copy_id``: the final copy of the new node;
- ``origin_data``: ``partial`` from when the restore on the old node is asked for, ``returned``
  once it succeeded;
- ``origin_healthy``, ``arrival_healthy``: the last start on each node;
- ``arrival_portainer``: the Portainer stack of the new node, for the way back;
- ``way_back``: ``{reason, step, phase}`` while the return is being undone.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.backup import locks
from ferryway_central.backup import model as bm
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Component, ComponentKind, Operation, OperationStatus, Stack
from ferryway_central.db.models_migration import MigrationState, StackMigration
from ferryway_central.db.models_operations import BackupCopy, LockResource, StepState
from ferryway_central.migration import guard, move
from ferryway_central.migration import model as m
from ferryway_central.migration import plan as mp
from ferryway_central.restores import model as rm
from ferryway_central.restores.children import failure_code

if TYPE_CHECKING:
    from ferryway_central.migration.alerting import MigrationRef
    from ferryway_central.migration.service import MigrationService

S = MigrationState
KEPT = (
    "return_stop",
    "return_state",
    "return_copy_id",
    "origin_data",
    "arrival_healthy",
    "arrival_portainer",
)
"""Bag keys a new return or the cleanup keeps."""


def _portainer_in(bag: dict[str, Any]) -> tuple[UUID | None, int | None]:
    """The Portainer stack the row pointed to on the new node, noted by :func:`switch_back`."""
    noted = bag.get("arrival_portainer") or {}
    text, stack_id = noted.get("instance"), noted.get("stack")
    if text is None or stack_id is None:
        return None, None
    return UUID(str(text)), int(stack_id)


def never_started(child: Operation) -> bool:
    """The child certainly did nothing on its node: never sent, or refused by the agent."""
    return child.sent_at is None or bool((child.result or {}).get("rejected"))


def down_containers(result: dict[str, Any]) -> list[str]:
    """The containers a stop or a start left down, for an alert."""
    return [
        f"{c.get('name')}: {c.get('status') or 'unknown'}/{c.get('health') or '-'}"
        for c in result.get("containers") or []
        if not c.get("up")
    ]


async def key_taken(db: AsyncSession, mig: StackMigration) -> bool:
    """Another stack of Ferryway uses the old key on the old node: the identity cannot move."""
    return (
        await db.scalar(
            select(Stack.id).where(
                Stack.node_id == mig.origin_node_id,
                Stack.key == (mig.expected_key or ""),
                Stack.deleted_at.is_(None),
                Stack.id != mig.stack_id,
            )
        )
        is not None
    )


async def _patch_parent_steps(
    svc: "MigrationService", mid: UUID, step: str, skipped: tuple[str, ...], done: str
) -> bool:
    """Go to ``step`` with the steps in between marked skipped."""
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        for name in skipped:
            await svc._set_step_named(db, mig, name, StepState.SKIPPED)
        await svc._goto(db, mig, step, done=done)
        await db.commit()
    return True


async def first_step(svc: "MigrationService", mid: UUID) -> bool:
    """After ``recheck``: the stop on the new node, or without one when that node is lost."""
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        lost = bool((parent.params or {}).get("arrival_lost"))
        partial = (mig.result or {}).get("origin_data") == "partial"
    if not lost:
        return await svc._go(mid, "stop_new", done="recheck")
    if partial:
        return await _patch_parent_steps(svc, mid, "data", ("stop_new", "copy"), "recheck")
    return await _patch_parent_steps(
        svc, mid, "switch_back", ("stop_new", "copy", "data"), "recheck"
    )


# --- steps --------------------------------------------------------------------------------------


async def next_step(svc: "MigrationService", mid: UUID, step: str) -> bool:
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        lost = bool((parent.params or {}).get("arrival_lost"))
        stack = await db.get(Stack, mig.stack_id)
        assert stack is not None
        bag = dict(mig.result or {})
        health = max(30, stack.health_timeout_minutes * 60)
        target, origin = mig.target_node_id, mig.origin_node_id
        hold_id = mig.stop_operation_id
        policies, stopped = mig.previous_policies or [], mig.stopped_containers or []
        key, origin_key = stack.key, mig.expected_key or stack.key
        items = list(mig.items)
        moves = mig.recreate_route == move.ROUTE
        max_down = stack.max_downtime_minutes
        copy_id = bag.get("return_copy_id")
        copy = await db.get(BackupCopy, UUID(str(copy_id))) if copy_id else None
        repo = await svc._repository(db, mig.stack_id)
        newest = await svc._newest_copy(db, mig.stack_id, repo, hot_ok=False)
        parent_snapshot = newest.data_snapshot_id if newest is not None else ""
    if bag.get("way_back"):
        return await _way_next(svc, mid)
    if step == "stop_new":
        await svc._new_child(
            mid,
            rm.TYPE_STACK_STOP,
            target,
            {"stack_key": key, "purpose": "relocate", "set_restart_policy_no": True},
        )
        return False
    if step == "copy":
        since = datetime.fromisoformat(str(bag["return_state"]["at"]))
        left = int(max_down * 60 - (utcnow() - since).total_seconds())
        if left <= 0:
            return await undo(svc, mid, "return_copy_failed", "copy")
        await svc._copy_child(
            mid,
            mode="final",
            parent_snapshot=parent_snapshot,
            limit_s=max(60, left),
            node_id=target,
            hold_id=str(bag.get("return_stop") or ""),
        )
        return False
    if step == "data":
        if copy is None:
            if lost:
                return await svc._fail(mid, "return_data_failed", step="data")
            return await undo(svc, mid, "return_data_failed", "data")
        if not items:
            return await svc._go(mid, "switch_back", done="data")
        # Before it is sent: from now on nobody knows what the old volumes hold.
        await svc._patch(mid, origin_data="partial")
        await svc._new_child(
            mid,
            rm.TYPE_DATA,
            origin,
            {
                "snapshot_id": copy.data_snapshot_id,
                "stack_key": origin_key,
                "items": [{**it, "overwrite_nonempty": True} for it in items],
            },
        )
        return False
    if step == "switch_back":
        if lost and svc._connected(target):
            # It came back meanwhile, maybe with the stack running: the ordinary return.
            return await svc._fail(mid, "arrival_back", step="switch_back")
        if moves and not await move.back_to_origin(svc, mid):
            # Portainer does not say that the stack is on the old environment again.
            if lost:
                return await svc._fail(mid, "portainer_unavailable", step="switch_back")
            return await undo(svc, mid, "portainer_unavailable", "switch_back")
        return await switch_back(svc, mid, lost=lost)
    if step == "start_old":
        if lost and svc._connected(target) and not await _quiet(svc, target, key):
            return False  # back with the stack running: its claim has it stopped first
        if hold_id is None:
            return await svc._go(mid, "close", done="start_old", origin_healthy=True)
        await svc._new_child(
            mid,
            rm.TYPE_STACK_START,
            origin,
            {
                "stack_key": origin_key,
                "mode": "held",
                "hold_operation_id": str(hold_id),
                "restore_restart_policy": True,
                "policies": policies,
                "containers": stopped,
                "health_timeout_s": health,
            },
        )
        return False
    if step == "close":
        return await _close(svc, mid)
    return False


async def _quiet(svc: "MigrationService", node_id: UUID, key: str) -> bool:
    """A connected node shows the stack not running, now."""
    if not await svc._fresh_inventory(node_id):
        return False
    async with svc.runtime.session_factory() as db:
        inv = await svc._inventory(db, node_id)
    return not mp.runs(inv, {key})


async def step_done(svc: "MigrationService", mid: UUID, step: str, child: Operation) -> None:
    ok = child.status == OperationStatus.SUCCEEDED.value
    res = child.result or {}
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        params = parent.params or {}
        bag = dict(mig.result or {})
    lost = bool(params.get("arrival_lost"))
    if bag.get("way_back"):
        await _way_done(svc, mid, child)
        return
    if step == "stop_new":
        await _stopped(svc, mid, child, copy_first=bool(params.get("copy_first", True)))
        return
    if step == "copy":
        copy_id = await svc._record_copy(child) if ok else None
        if copy_id is None or not bool((res.get("copy") or {}).get("complete", True)):
            # Not restored: files it could not read would be deleted on the old node.
            await undo(svc, mid, "return_copy_failed", "copy")
            return
        # What the new node wrote since the switch: kept while the migration is open and while
        # the stack stays on the new node, then a regular copy (``maintenance.plan``).
        await svc._go(mid, "data", done="copy", return_copy_id=str(copy_id))
        return
    if step == "data":
        if ok:
            await svc._go(mid, "switch_back", done="data", origin_data="returned")
        elif lost:
            await svc._fail(mid, "return_data_failed", step="data")
        else:
            await undo(svc, mid, "return_data_failed", "data")
        return
    if step == "start_old":
        healthy = ok and bool(res.get("healthy"))
        if not healthy and never_started(child) and not lost:
            await undo(svc, mid, "origin_start_failed", "start_old")
            return
        async with svc.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            if healthy:
                mig.stop_operation_id = None
            mig.result = {**(mig.result or {}), "origin_healthy": healthy}
            ref = await svc._ref(db, mig, mig.origin_node_id)
            await db.commit()
        if not healthy:
            await svc._alerts().stack_not_restarted(ref, down_containers(res), "return_not_healthy")
        await svc._go(mid, "close", done="start_old")


async def _stopped(
    svc: "MigrationService", mid: UUID, child: Operation, *, copy_first: bool
) -> None:
    ok = child.status == OperationStatus.SUCCEEDED.value
    res = child.result or {}
    code = failure_code(res) if not ok else "none"
    held = bool(res.get("held", ok))
    now = utcnow()
    if ok or held:
        told = bm.ms_time(int(res.get("stopped_at_unix_ms") or 0))
        sent = child.sent_at or now
        async with svc.runtime.session_factory() as db:
            mig = await db.get(StackMigration, mid, with_for_update=True)
            assert mig is not None
            before = (mig.result or {}).get("return_state") or {}
            same = (mig.result or {}).get("return_stop") == mp.hold_of(res, child.id)
            stopped = [str(x) for x in res.get("stopped") or []]
            mig.result = {
                **(mig.result or {}),
                "return_stop": mp.hold_of(res, child.id),
                "return_state": {
                    # A repeated stop under the same hold finds nothing running: the
                    # containers the first one stopped are still those to start.
                    "stopped": sorted({*stopped, *(before.get("stopped") or [])})
                    if same
                    else stopped,
                    "policies": mp.policies_of(res),
                    "at": (told if told is not None and sent <= told <= now else now).isoformat(),
                },
            }
            await svc._audit(db, "migration.arrival_stopped", mig, operation=str(child.id))
            await db.commit()
        if not ok:
            await undo(svc, mid, "return_stop_failed", "stop_new")
        elif copy_first:
            await svc._go(mid, "copy", done="stop_new")
        else:
            await _patch_parent_steps(svc, mid, "switch_back", ("copy", "data"), "stop_new")
        return
    if code == "stack_unknown" and not copy_first:
        # No container of the stack is left on the new node: nothing to stop there.
        await _patch_parent_steps(svc, mid, "switch_back", ("copy", "data"), "stop_new")
        return
    if code == "closed_by_admin":
        # The agent may hold the stack stopped: nothing is started without a decision.
        await _stay(
            svc, mid, "return_stop_unknown", "stop_new", "return_stop_unknown", [], str(child.id)
        )
        return
    down = down_containers(res)
    if down:
        # The agent starts again what it had stopped, and could not start all of it.
        await _stay(svc, mid, "return_stop_failed", "stop_new", "arrival_not_healthy", down, None)
        return
    await svc._fail(mid, "return_stop_failed", step="stop_new")


async def _stay(
    svc: "MigrationService",
    mid: UUID,
    reason: str,
    step: str,
    alert: str,
    down: list[str],
    hold: str | None,
) -> None:
    """The return ends with the stack on the new node and not (surely) running there."""
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        await svc._end(
            db,
            mig,
            parent,
            OperationStatus.FAILED,
            reason,
            S.PENDING_CONFIRMATION.value,
            step=step,
        )
        bag = dict(mig.result or {})
        if hold is not None:
            bag["return_stop"] = hold
        mig.result = {**bag, "way_back": None, "arrival_healthy": False}
        await svc._audit(db, "migration.return.failed", mig, reason=reason)
        ref = await svc._ref(db, mig, mig.target_node_id)
        await db.commit()
    await svc._alerts().stack_not_restarted(ref, down, alert)


async def closed_by_hold(
    svc: "MigrationService", db: AsyncSession, mig: StackMigration, parent: Operation
) -> tuple[str, tuple["MigrationRef", list[str]] | None]:
    """The state of a return closed by the recovery hold, and whom the alert "not started
    again" is about: a stack stopped by the return is started nowhere while held."""
    stack = await db.get(Stack, mig.stack_id)
    if stack is not None and stack.node_id == mig.origin_node_id:
        mig.result = {**(mig.result or {}), "origin_healthy": False}
        ref = await svc._ref(db, mig, mig.origin_node_id)
        return S.RETURNED.value, (ref, list(mig.stopped_containers or []))
    sent = await guard.earlier_stop(db, parent.id, mig.target_node_id)
    if sent is None:
        return S.PENDING_CONFIRMATION.value, None
    bag = dict(mig.result or {})
    bag.setdefault("return_stop", str(sent.id))
    mig.result = {**bag, "way_back": None, "arrival_healthy": False}
    ref = await svc._ref(db, mig, mig.target_node_id)
    return S.PENDING_CONFIRMATION.value, (
        ref,
        list((bag.get("return_state") or {}).get("stopped") or []),
    )


async def switch_back(svc: "MigrationService", mid: UUID, *, lost: bool) -> bool:
    """The identity switch back (reason ``migration_return``): the start of the old stack is
    then a start on the stack's current node. The new node's stack stays stopped and intact as a
    remnant (P31); a lost node's claim is what stops it when it returns."""
    now = utcnow()
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        stack = await db.get(Stack, mig.stack_id, with_for_update=True)
        assert stack is not None
        new_key = stack.key
        mig.result = {
            **(mig.result or {}),
            "arrival_portainer": {
                "instance": str(stack.portainer_instance_id)
                if stack.portainer_instance_id
                else None,
                "stack": stack.portainer_stack_id,
            },
        }
        await svc._move_identity(
            db,
            mig,
            stack,
            node_id=mig.origin_node_id,
            key=mig.expected_key or stack.key,
            portainer=(mig.origin_portainer_instance_id, mig.origin_portainer_stack_id),
            operation_id=mig.return_operation_id,
            reason="migration_return",
            now=now,
            left_unreachable=lost,
        )
        mig.arrival_objects = mp.ledger_add(
            mig.arrival_objects, "container", new_key, created=True, filled=False, at=now
        )
        await svc._goto(db, mig, "start_old", done="switch_back")
        await db.commit()
    svc._configuration_changed()
    return True


async def _close(svc: "MigrationService", mid: UUID) -> bool:
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        await svc._end(db, mig, parent, OperationStatus.SUCCEEDED, None, S.RETURNED.value)
        if (mig.result or {}).get("origin_healthy") is False:
            mig.failure_step, mig.failure_reason = "start_old", "origin_not_healthy"
        await svc._audit(db, "migration.returned", mig)
        ref = await svc._ref(db, mig, mig.origin_node_id)
        await db.commit()
    await svc._alerts().settled(ref)
    await svc._forget_after_final()
    return False


# --- way back ------------------------------------------------------------------------------------


async def undo(svc: "MigrationService", mid: UUID, reason: str, step: str) -> bool:
    """Undo the return: identity back to the new node if it had moved, then its start."""
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        stack = await db.get(Stack, mig.stack_id)
        assert stack is not None
        moved = stack.node_id == mig.origin_node_id
        mig.result = {
            **(mig.result or {}),
            "current": None,
            "way_back": {
                "reason": reason,
                "step": step,
                "phase": "identity" if moved else "arrival_start",
            },
        }
        mig.failure_step, mig.failure_reason = step, reason
        await svc._goto(db, mig, "rollback")
        await db.commit()
    return True


async def _way_next(svc: "MigrationService", mid: UUID) -> bool:
    now = utcnow()
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        stack = await db.get(Stack, mig.stack_id, with_for_update=True)
        assert stack is not None
        bag = dict(mig.result or {})
        way = dict(bag["way_back"])
        if way["phase"] == "identity":
            await svc._move_identity(
                db,
                mig,
                stack,
                node_id=mig.target_node_id,
                key=mig.recreated_key or mig.expected_key or stack.key,
                portainer=_portainer_in(bag),
                operation_id=mig.return_operation_id,
                reason="migration",
                now=now,
            )
            mig.arrival_objects = [
                e for e in mig.arrival_objects or [] if e.get("kind") != "container"
            ]
            mig.result = {**bag, "way_back": {**way, "phase": "arrival_start"}}
            await db.commit()
            moved = True
        else:
            moved = False
            # The start may wait for the new node for hours: the old node is free meanwhile.
            await locks.release(db, parent.id, LockResource.NODE, mig.origin_node_id)
            target, key = mig.target_node_id, stack.key
            health = max(30, stack.health_timeout_minutes * 60)
            state = bag.get("return_state") or {}
            hold = str(bag.get("return_stop") or "")
            moves = mig.recreate_route == move.ROUTE
            await db.commit()
    if moved:
        svc._configuration_changed()
        return True
    if moves:
        # Best effort: nothing starts by itself from an inactive record without updates, and the
        # confirmation puts it on the new environment again (``updates``).
        await move.on_to_arrival(svc, mid)
    await svc._new_child(
        mid,
        rm.TYPE_STACK_START,
        target,
        {
            "stack_key": key,
            "mode": "held",
            "hold_operation_id": hold,
            "restore_restart_policy": True,
            "policies": state.get("policies") or [],
            "containers": state.get("stopped") or [],
            "health_timeout_s": health,
            "rollback": True,
            **svc._patient("arrival_waiting"),
        },
    )
    return False


async def _way_done(svc: "MigrationService", mid: UUID, child: Operation) -> None:
    res = child.result or {}
    healthy = child.status == OperationStatus.SUCCEEDED.value and bool(res.get("healthy"))
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        way = dict((mig.result or {}).get("way_back") or {})
    reason, step = str(way.get("reason") or "return_stop_failed"), str(way.get("step") or "")
    if not healthy:
        await _stay(svc, mid, reason, step, "arrival_not_healthy", down_containers(res), None)
        return
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        parent = await svc._stretch(db, mig)
        assert parent is not None
        await svc._end(
            db,
            mig,
            parent,
            OperationStatus.FAILED,
            reason,
            S.PENDING_CONFIRMATION.value,
            step=step,
        )
        mig.result = {
            **(mig.result or {}),
            "way_back": None,
            "arrival_healthy": True,
            "return_stop": None,
            "return_state": None,
        }
        await svc._audit(db, "migration.return.undone", mig, reason=reason)
        ref = await svc._ref(db, mig, mig.target_node_id)
        await db.commit()
    await svc._alerts().stack_restarted(ref)


# --- "start on the new node" ----------------------------------------------------------------------


async def start_new(
    svc: "MigrationService",
    mid: UUID,
    user: str,
    *,
    confirm: Callable[..., Awaitable[None]],
) -> UUID:
    """Start the stack on the new node again after a return that left it stopped there. Refused
    while the old node shows it running; an old node that does not answer is no obstacle (its
    claim is open: it is stopped there as soon as it shows)."""
    from ferryway_central.migration.service import MigrationRefusedError

    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid)
        if mig is None:
            raise MigrationRefusedError("migration not found", code="not_found", status=404)
        await _start_new_gate(svc, db, mig)
        origin, key = mig.origin_node_id, mig.expected_key or ""
    if svc._connected(origin):
        if not await svc._fresh_inventory(origin, m.REQUEST_INVENTORY):
            raise MigrationRefusedError("the old node does not answer", code="origin_unreachable")
        async with svc.runtime.session_factory() as db:
            inv = await svc._inventory(db, origin)
        if mp.runs(inv, {key}):
            raise MigrationRefusedError("the stack runs on the old node", code="old_stack_running")
    now = utcnow()
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        await _start_new_gate(svc, db, mig)
        stack = await db.get(Stack, mig.stack_id)
        assert stack is not None
        bag = dict(mig.result or {})
        state = bag.get("return_state") or {}
        containers = list(state.get("stopped") or []) or sorted(
            comp.key
            for comp in await db.scalars(
                select(Component).where(Component.stack_id == mig.stack_id)
            )
            if comp.kind == ComponentKind.CONTAINER.value and comp.present
        )
        await confirm(db, mig)
        op = await svc.create_child(
            db,
            type_=rm.TYPE_STACK_START,
            node_id=mig.target_node_id,
            stack_id=mig.stack_id,
            restore_id=None,
            parent_id=None,
            requested_by=user,
            params={
                "stack_key": stack.key,
                "mode": "held",
                "hold_operation_id": str(bag.get("return_stop") or ""),
                "restore_restart_policy": True,
                "policies": state.get("policies") or [],
                "containers": containers,
                "health_timeout_s": max(30, stack.health_timeout_minutes * 60),
                "start_new": True,
            },
            now=now,
            migration_id=mig.id,
        )
        mig.result = {**bag, "start_new": str(op.id)}
        mig.updated_at = now
        op_id = op.id
        await db.commit()
    svc.kick_child(op_id)
    return op_id


async def _start_new_gate(svc: "MigrationService", db: AsyncSession, mig: StackMigration) -> None:
    from ferryway_central.migration.service import MigrationRefusedError
    from ferryway_central.recovery import hold

    if await svc.runtime.recovery_hold.held(db):
        raise MigrationRefusedError(hold.MESSAGE, code="recovery_hold")
    if not (await svc._flags(db, mig, admin=True))["start_new"]:
        raise MigrationRefusedError("not possible in this state", code="wrong_state")
    if not svc._connected(mig.target_node_id):
        raise MigrationRefusedError("the new node is not connected", code="arrival_unreachable")


async def started_new(svc: "MigrationService", mid: UUID, op: Operation) -> None:
    """The outcome of :func:`start_new`."""
    res = op.result or {}
    healthy = op.status == OperationStatus.SUCCEEDED.value and bool(res.get("healthy"))
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        if healthy and mig.state == S.PENDING_CONFIRMATION.value:
            mig.failure_step = mig.failure_reason = None
            mig.updated_at = utcnow()
            mig.result = {
                **(mig.result or {}),
                "arrival_healthy": True,
                "return_stop": None,
                "return_state": None,
            }
        ref = await svc._ref(db, mig, mig.target_node_id)
        await db.commit()
    if healthy:
        await svc._alerts().stack_restarted(ref)
    else:
        await svc._alerts().stack_not_restarted(ref, down_containers(res), "arrival_not_healthy")


__all__ = ["KEPT", "first_step", "key_taken", "next_step", "start_new", "started_new", "step_done"]
