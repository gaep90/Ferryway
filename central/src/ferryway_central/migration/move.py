"""Route ``portainer_move``: Portainer moves its own stack to another of its environments
(docs/dev/phase2-portainer-design.md, 1.6). ``associate`` takes the record there and touches no
container, ``start`` runs it from Portainer's own files. Id, Git link, webhook and access rules
stay, and the old containers stay intact on the old node. No ``DELETE`` on any path.

``start`` answers when ``compose up`` ended, and then writes the record as it had read it, over any
``associate`` made meanwhile (A4): nothing is associated back before the start has settled. The
time it was sent is committed first (``portainer_create_sent_at``), so a restart settles it too.

Bag ``move``: ``begun`` (the record may be on the new environment), ``old`` and ``new`` (the
environments), ``failed`` (Portainer answered that the start failed: 2.39 leaves no trace of it
in the record), ``outcome`` (how the start ended, once certain), ``back`` (Portainer showed the
record on the old environment again), ``loud`` (the record may be active on the new one: the
polling of 2.45 may start the stack there).

Functions of :class:`~ferryway_central.migration.service.MigrationService`, which runs them."""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Stack
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.migration import guard
from ferryway_central.migration import model as m
from ferryway_central.migration import plan as mp
from ferryway_central.portainer import updates
from ferryway_central.portainer.client import (
    NO_ANSWER,
    STACK_ACTIVE,
    STACK_DEPLOY_FAILED,
    STACK_DEPLOYING,
    STACK_INACTIVE,
    PortainerClient,
    PortainerError,
    RawStack,
)
from ferryway_central.restores import model as rm
from ferryway_central.security import crypto

if TYPE_CHECKING:
    from ferryway_central.migration.service import MigrationService

log = logging.getLogger(__name__)

ROUTE = "portainer_move"
BACK_TRIES = 4
BACK_PAUSE = 3.0
"""How often, and how far apart (seconds), a rollback asks Portainer to take the record back
before it stops and leaves the decision to the administrator."""
BACK_WITHIN = 30.0
"""Seconds "Start on the old node" gives Portainer for the same, with the stack stopped."""
READ_PAUSE = 2.0


@dataclass(frozen=True)
class _Move:
    access: Any = field(repr=False)
    old: int
    new: int
    """The environments of the two nodes."""
    stack_id: int
    project: str

    def ours(self, record: RawStack, *places: int) -> bool:
        return (
            record.stack.name.lower() == self.project.lower() and record.stack.endpoint_id in places
        )


async def _of(
    svc: "MigrationService", db: AsyncSession, mig: StackMigration, to: str | None
) -> _Move | None:
    """None when a node is not linked any more to the Portainer that has the stack, as the
    environment noted when the move began. ``to``: the only node that counts (``old``, ``new``:
    the other one may be lost), ``any`` of them (to read), or None for both."""
    noted = (mig.result or {}).get("move") or {}
    begun = bool(noted.get("begun"))
    strict = {None: ("old", "new"), "any": ()}.get(to, (to,))
    places = {k: int(noted[k]) for k in ("old", "new")} if begun else {}
    access: Any = None
    for side, node_id in (("old", mig.origin_node_id), ("new", mig.target_node_id)):
        found = await updates.access_on(db, svc.runtime, node_id, mig.origin_portainer_instance_id)
        if found is not None and places.get(side, found[1]) == found[1]:
            access, places[side] = found[0], found[1]
        elif side in strict or not begun:
            return None
    if access is None or mig.origin_portainer_stack_id is None:
        return None
    project = (mig.expected_key or "").split(":", 1)[-1]
    return _Move(access, places["old"], places["new"], mig.origin_portainer_stack_id, project)


async def _load(
    svc: "MigrationService", mid: UUID, to: str | None = None
) -> tuple[StackMigration, _Move | None]:
    async with read_session(svc.runtime.session_factory) as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        return mig, await _of(svc, db, mig, to)


def _client(svc: "MigrationService", move: _Move) -> PortainerClient:
    assert svc.runtime.portainer is not None
    client: PortainerClient = svc.runtime.portainer.client(move.access)
    return client


async def _note(svc: "MigrationService", mid: UUID, **values: Any) -> None:
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        bag = dict(mig.result or {})
        mig.result = {**bag, "move": {**(bag.get("move") or {}), **values}}
        await db.commit()


async def _associate(
    svc: "MigrationService", client: PortainerClient, move: _Move, to: int, *places: int
) -> RawStack:
    """The record on environment ``to``, inactive, as Portainer shows it afterwards. It is read
    right before: only this stack, on one of ``places``, is moved."""
    assert svc.runtime.portainer is not None
    async with svc.runtime.portainer.write_lock(move.access.id):
        record = await client.raw_stack(move.stack_id)
        if not move.ours(record, *places):
            raise PortainerError("another stack, or moved elsewhere", code="stack_changed")
        if record.stack.status == STACK_DEPLOYING:
            # A deployment writes the record again when it ends, over the associate (A4).
            raise PortainerError("Portainer is deploying the stack", code="timeout")
        if record.stack.endpoint_id != to or record.stack.status != STACK_INACTIVE:
            await client.associate_stack(move.stack_id, to, running=False)
            record = await client.raw_stack(move.stack_id)
        if not move.ours(record, to) or record.stack.status != STACK_INACTIVE:
            raise PortainerError("the stack did not move", code="bad_answer")
        return record


async def problem(
    svc: "MigrationService", mid: UUID, *, arrived: bool = False, lost: bool = False
) -> str | None:
    """Asked before anything is stopped: Portainer answers and has the stack where it should be
    (``arrived``: on the new environment, for a return, or already back). Deleted in Portainer it
    cannot be moved, but nothing of it can start on either node: a return does without."""
    _mig, move = await _load(svc, mid, "old" if arrived else None)
    if move is None:
        return "portainer_unavailable"
    try:
        async with _client(svc, move) as client:
            record = await client.raw_stack(move.stack_id)
    except PortainerError as err:
        if err.code != "not_found":
            return "portainer_unavailable"
        return None if arrived else "portainer_stack_changed"
    if not move.ours(record, move.old, *([move.new] if arrived else [])):
        return "portainer_stack_changed"
    if arrived and not lost and not await quiet(svc, mid):
        return "portainer_unavailable"  # its polling could start the stack after the stop
    return None


# --- forward -------------------------------------------------------------------------------------


async def _place(
    svc: "MigrationService", client: PortainerClient, mid: UUID, move: _Move
) -> str | None:
    """The record on the new environment, inactive. Returns why not, for the rollback."""
    mig, _same = await _load(svc, mid)
    record = await client.raw_stack(move.stack_id)
    begun = bool(((mig.result or {}).get("move") or {}).get("begun"))
    places = (move.old, move.new) if begun else (move.old,)
    if not move.ours(record, *places):
        # Somebody moved it, or another stack has the number: it is left alone.
        return "portainer_stack_changed"
    if not begun and await updates.still_suspended(svc.runtime, StackMigration, mid) is False:
        return "updates_not_suspended"
    if any(
        updates.same_name(s.name, move.project) and s.id != move.stack_id
        for s in await client.stacks(move.new)
    ):
        return "recreate_failed"
    await _begin(svc, mid, record, move)
    record = await _associate(svc, client, move, move.new, *places)
    if record.stack.webhook:
        return "updates_not_suspended"
    return None


async def hand_over(svc: "MigrationService", mid: UUID) -> bool:
    """C4 when the agent creates the containers: Portainer gets the record only and starts
    nothing. It stays inactive until the end, as after a ``start``. False: the step is over for
    now, undone or waiting for Portainer."""
    _mig, move = await _load(svc, mid)
    if move is None:
        await svc._rollback(mid, "portainer_unavailable")
        return False
    why = await guard.old_stack_problem(svc, mid, wait=m.ORIGIN_SILENT)
    try:
        if why is None:
            async with _client(svc, move) as client:
                why = await _place(svc, client, mid, move)
    except PortainerError as err:
        if err.code in NO_ANSWER:
            await svc._wait_portainer(mid, m.PORTAINER_SWITCH_WAIT)
            return False
        changed = err.code in ("not_found", "stack_changed")
        why = "portainer_stack_changed" if changed else "recreate_failed"
    if why is not None:
        await svc._rollback(mid, why)
        return False
    return True


async def forward(svc: "MigrationService", mid: UUID) -> bool:
    """C4: ``associate`` with the new environment, then ``start`` there, once."""
    mig, move = await _load(svc, mid)
    if mig.portainer_create_sent_at is not None:
        return await _settle_forward(svc, mid)
    if move is None:
        return await svc._rollback(mid, "portainer_unavailable")
    found = await guard.old_stack_problem(svc, mid, wait=m.ORIGIN_SILENT)
    if found is not None:
        return await svc._rollback(mid, found)
    wait = await _deploy_wait(svc, mig)
    try:
        async with _client(svc, move) as client:
            why = await _place(svc, client, mid, move)
            if why is not None:
                return await svc._rollback(mid, why)
            async with svc.runtime.session_factory() as db:
                row = await db.get(StackMigration, mid, with_for_update=True)
                assert row is not None
                row.portainer_create_sent_at = utcnow()
                row.result = {**(row.result or {}), "arrival_touched": True}
                await db.commit()
            answer = await client.start_stack(move.stack_id, move.new, wait)
    except PortainerError as err:
        if err.code in NO_ANSWER:
            return await svc._wait_portainer(mid, m.PORTAINER_SWITCH_WAIT)
        changed = err.code in ("not_found", "stack_changed")
        return await svc._rollback(mid, "portainer_stack_changed" if changed else "recreate_failed")
    if answer in ("not_sent", "refused"):
        # Portainer ran nothing: the new node is as it was.
        async with svc.runtime.session_factory() as db:
            row = await db.get(StackMigration, mid, with_for_update=True)
            assert row is not None
            row.portainer_create_sent_at = None
            row.result = {**(row.result or {}), "arrival_touched": False}
            await db.commit()
        if answer == "not_sent":
            return await svc._wait_portainer(mid, m.PORTAINER_SWITCH_WAIT)
        return await svc._rollback(mid, "recreate_failed")
    if answer in ("failed", "no_image"):
        await _note(svc, mid, failed=True, no_image=answer == "no_image")
    return await _settle_forward(svc, mid)


async def _begin(svc: "MigrationService", mid: UUID, record: RawStack, move: _Move) -> None:
    """Before the first ``associate``: the record is to be put right at the end, with or without
    Git updates to put back."""
    keys = svc.runtime.keys
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None and keys is not None
        bag = dict(mig.result or {})
        if mig.updates_state != updates.SUSPENDED:
            saved = {"auto": None, "active": record.stack.status != STACK_INACTIVE, "git": False}
            crypto.seal(keys.db_secrets, mig, updates.COLUMN, json.dumps(saved).encode())
            mig.updates_state = updates.SUSPENDED
            bag["updates"] = {
                "kinds": [],
                "stack": mig.origin_portainer_stack_id,
                "instance": str(mig.origin_portainer_instance_id),
                "project": (mig.expected_key or "").split(":", 1)[-1],
            }
        mig.result = {**bag, "move": {"begun": True, "old": move.old, "new": move.new}}
        await db.commit()


async def _settle_forward(svc: "MigrationService", mid: UUID) -> bool:
    outcome = await settled(svc, mid)
    if outcome == "unknown":
        # It may still start the stack on the new node, and would write the record over an
        # associate: nothing is moved back and the old node is not started.
        return await svc._block(
            mid,
            "portainer_deploy_unknown",
            step="recreate",
            alert="portainer_deploy_unknown",
            portainer_error="deploy_unknown",
        )
    if outcome != "deployed":
        await svc._patch(mid, portainer_error="deploy")
        mig, _move = await _load(svc, mid, "any")
        if ((mig.result or {}).get("move") or {}).get("no_image"):
            return await svc._rollback(mid, "portainer_no_image")
        return await svc._rollback(mid, "recreate_failed")
    await quiet(svc, mid)
    async with svc.runtime.session_factory() as db:
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        mig.phase = mig.phase_until = None
        await svc._goto(db, mig, "health", done="recreate")
        await db.commit()
    return True


async def _deploy_wait(svc: "MigrationService", mig: StackMigration) -> timedelta:
    async with read_session(svc.runtime.session_factory) as db:
        stack = await db.get(Stack, mig.stack_id)
    return rm.portainer_deploy_wait(max(30, (stack.health_timeout_minutes if stack else 5) * 60))


async def settled(svc: "MigrationService", mid: UUID, *, now_only: bool = False) -> str:
    """How the ``start`` ended (:func:`_outcome`). A certain end is noted: :func:`quiet` then
    makes the record inactive, and it could not be read a second time."""
    mig, _move = await _load(svc, mid, "any")
    noted = ((mig.result or {}).get("move") or {}).get("outcome")
    if noted and mig.portainer_create_sent_at is not None:
        return str(noted)
    outcome = await _outcome(svc, mid, now_only=now_only)
    if outcome in ("deployed", "failed") and not now_only:
        await _note(svc, mid, outcome=outcome)
    return outcome


async def _outcome(svc: "MigrationService", mid: UUID, *, now_only: bool) -> str:
    """How the ``start`` ended: ``deployed`` (active on the new environment), ``failed``,
    ``absent`` (the record is not there), ``unknown``. ``Status`` 2 says nothing: 2.39 and 2.45
    show it while the start runs, 2.39 also after it failed. It counts as failed only when
    Portainer had answered so, or, for an administrator (``now_only``: one read), once the time a
    start can take is over."""
    mig, move = await _load(svc, mid, "any")
    sent_at = mig.portainer_create_sent_at
    if sent_at is None:
        return "deployed"
    noted = (mig.result or {}).get("move") or {}
    if noted.get("back"):
        return "absent"  # it had settled before the record was taken back
    failed = bool(noted.get("failed"))
    wait = await _deploy_wait(svc, mig)
    left = min(max(sent_at + wait - utcnow(), timedelta(0)), wait)
    loop = asyncio.get_running_loop()
    until = loop.time() + left.total_seconds()  # a clock set back does not make it longer
    if move is None:
        return "absent" if now_only and not left else "unknown"
    while True:
        svc.stop_if_closing()
        over = loop.time() >= until
        try:
            async with _client(svc, move) as client:
                record = await client.raw_stack(move.stack_id)
        except PortainerError as err:
            if err.code == "not_found" and (failed or over):
                return "absent"
        else:
            if not move.ours(record, move.new):
                return "absent" if move.ours(record, move.old) and (failed or over) else "unknown"
            if record.stack.status == STACK_ACTIVE:
                return "deployed"
            if record.stack.status == STACK_DEPLOY_FAILED or failed:
                return "failed"
            if now_only and over:
                return "failed"
        if now_only or over:
            return "unknown"
        await asyncio.sleep(READ_PAUSE)


# --- the record during a rollback and a return ---------------------------------------------------


async def quiet(svc: "MigrationService", mid: UUID) -> bool:
    """2.45 polls an active record whatever ``AutoUpdate`` says: on the new node it stays inactive
    until the end, or a poll would start the stack there after a stop. False: it may be polled.
    Nothing is changed for a stack that is not polled."""
    _mig, move = await _load(svc, mid, "new")
    done = False
    if move is not None:
        try:
            async with _client(svc, move) as client:
                record = await client.raw_stack(move.stack_id)
                if (
                    move.ours(record, move.new)
                    and record.stack.polling
                    and record.stack.status != STACK_INACTIVE
                ):
                    record = await _associate(svc, client, move, move.new, move.new)
                done = not record.stack.polling or record.stack.status == STACK_INACTIVE
        except PortainerError as err:
            done = err.code == "not_found"
    await _note(svc, mid, loud=not done)
    return done


async def back_to_origin(
    svc: "MigrationService", mid: UUID, *, tries: int = BACK_TRIES, within: float | None = None
) -> bool:
    """The record on the old environment again, inactive until the stack runs there. False:
    Portainer does not say so, or not ``within`` seconds: a backup of its configuration keeps it
    to itself for as long as the archive takes."""
    try:
        async with asyncio.timeout(within):
            if not await _record_to(svc, mid, "old", tries):
                return False
    except TimeoutError:
        return False
    await _note(svc, mid, back=True)
    return True


async def on_to_arrival(svc: "MigrationService", mid: UUID) -> bool:
    """The record on the new environment again, for a return that is undone."""
    return await _record_to(svc, mid, "new", BACK_TRIES)


async def _record_to(svc: "MigrationService", mid: UUID, side: str, tries: int) -> bool:
    for attempt in range(tries):
        if attempt:
            await svc._pause(BACK_PAUSE)
        _mig, move = await _load(svc, mid, side)
        if move is None:
            return False
        to = move.old if side == "old" else move.new
        try:
            async with _client(svc, move) as client:
                record = await client.raw_stack(move.stack_id)
                if not move.ours(record, to) or record.stack.status == STACK_DEPLOYING:
                    await _associate(svc, client, move, to, move.old, move.new)
            return True
        except PortainerError as err:
            if err.code == "not_found":
                return True  # deleted in Portainer: it starts nothing on either node
            if err.code not in NO_ANSWER:
                log.warning("Portainer stack %d not moved back: %s", move.stack_id, err.code)
                return False
    return False


async def rollback_record(svc: "MigrationService", mid: UUID) -> str | None:
    """The rollback's phase ``record``: after the new node was cleared, before the old one is
    started. Returns why not (``MigrationDetail.blocked_by``), or None."""
    if not await back_to_origin(svc, mid):
        return "portainer_stack_left"
    async with read_session(svc.runtime.session_factory) as db:
        mig = await db.get(StackMigration, mid)
        assert mig is not None
        touched = bool((mig.result or {}).get("arrival_touched"))
        loud = bool(((mig.result or {}).get("move") or {}).get("loud"))
        target = mig.target_node_id
        keys = {k for k in (mig.recreated_key, mig.expected_key) if k}
    if not touched:
        return None
    # A poll or a user may have started it there after the stop; now Portainer cannot any more.
    if not await svc._fresh_inventory(target, m.REQUEST_INVENTORY):
        return "arrival_running" if loud else None
    async with read_session(svc.runtime.session_factory) as db:
        return "arrival_running" if mp.runs(await svc._inventory(db, target), keys) else None


__all__ = [
    "ROUTE",
    "back_to_origin",
    "forward",
    "on_to_arrival",
    "problem",
    "quiet",
    "rollback_record",
    "settled",
]
