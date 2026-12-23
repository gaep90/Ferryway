"""Portainer's Git updates of a stack that Ferryway stops on its node: a webhook or the polling
starts a stopped stack again, on the old node (docs/dev/phase2-portainer-design.md, 1.3). They
are suspended before the stop and put back where the stack ends up.

Used by a migration and by a restore on another node. Both rows have ``updates_state`` and
``origin_auto_update`` (sealed: the webhook's id is enough to redeploy the stack); their safe bag
``result`` has ``updates``: ``{kinds, stack, instance, project, next_try}``.

``suspended`` is committed before Portainer is asked anything, so whatever happens next the saved
settings are put back. Who may put them back is read from the state of the row, by the sweep of
its service (:func:`due`): no exit of a run has to remember it."""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.clock import utcnow
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import Node, PortainerInstance, PortainerMatch, Stack
from ferryway_central.db.models_migration import MigrationState, StackMigration
from ferryway_central.db.models_restore import ClaimKind, Restore, StackKeyClaim
from ferryway_central.portainer.client import (
    STACK_ACTIVE,
    STACK_DEPLOYING,
    STACK_INACTIVE,
    PortainerClient,
    PortainerError,
    RawStack,
)
from ferryway_central.runtime import Runtime
from ferryway_central.security import crypto

log = logging.getLogger(__name__)

SUSPENDED = "suspended"
PENDING = "restore_pending"
RESTORED = "restored"
DROPPED = "dropped"

PORTAINER_MOVE = "portainer_move"
"""The route (``migration.routes``) where the stack stays the same one on the new node."""
COLUMN = "origin_auto_update"
RETRY = timedelta(minutes=2)
DEPLOY_WAIT = timedelta(minutes=2)
"""How long a redeploy that Portainer had already started may take before the suspension."""

SILENT = timedelta(minutes=3)
"""How long Portainer may be silent right before the new stack is created."""
SILENT_PAUSE = 3.0

Row = StackMigration | Restore
Model = type[StackMigration] | type[Restore]

_BETWEEN = frozenset(
    {
        MigrationState.SWITCHING.value,
        MigrationState.ROLLING_BACK.value,
        MigrationState.ROLLBACK_FAILED.value,
        MigrationState.PENDING_CONFIRMATION.value,
        MigrationState.RETURNING.value,
        MigrationState.CLEANING.value,
    }
)
"""The stack is, or may be, held stopped on the node where Portainer would start it."""


@dataclass(frozen=True)
class Place:
    """The Portainer stack of a row and the environment it belongs to now."""

    access: Any = field(repr=False)
    endpoint: int
    stack_id: int
    project: str
    also: tuple[int, ...] = ()
    """The other environment of a move: the record may still be there."""


async def _load(db: AsyncSession, model: Model, row_id: UUID, *, lock: bool = False) -> Row | None:
    row: Any = await db.get(model, row_id, with_for_update=lock or None)
    return cast(Row | None, row)


def bag_of(row: Row) -> dict[str, Any]:
    return dict((row.result or {}).get("updates") or {})


def view(row: Row) -> dict[str, Any] | None:
    """The API's ``updates``."""
    if row.updates_state is None:
        return None
    if not bag_of(row).get("kinds") and row.updates_state != PENDING:
        return None  # a move notes only where the record belongs, until that is missing
    return {"state": row.updates_state, "kinds": list(bag_of(row).get("kinds") or [])}


def same_name(a: str, b: str) -> bool:
    return a.lower() == b.lower()


async def access_on(
    db: AsyncSession, runtime: Runtime, node_id: UUID | None, instance: UUID | None
) -> tuple[Any, int] | None:
    """The Portainer ``instance`` and the environment of the node in it; None when the node is
    linked to another one now, or to none: nothing is asked of that one."""
    from ferryway_central.portainer.sync import access_of

    node = await db.get(Node, node_id) if node_id else None
    if (
        node is None
        or instance is None
        or node.portainer_instance_id != instance
        or node.portainer_endpoint_id is None
        or node.portainer_match != PortainerMatch.MATCHED.value
        or runtime.keys is None
        or runtime.portainer is None
    ):
        return None
    inst = await db.get(PortainerInstance, instance)
    if inst is None:
        return None
    return access_of(inst, runtime.keys.db_secrets), int(node.portainer_endpoint_id)


async def _home(db: AsyncSession, row: Row) -> UUID | None:
    """The node the stack belongs to, for Portainer."""
    if isinstance(row, Restore):
        return row.source_node_id
    if row.recreate_route == PORTAINER_MOVE:
        stack = await db.get(Stack, row.stack_id)
        if stack is not None and stack.node_id == row.target_node_id:
            return row.target_node_id
    return row.origin_node_id


async def place_of(db: AsyncSession, runtime: Runtime, row: Row) -> Place | None:
    bag = bag_of(row)
    if not bag.get("stack") or not bag.get("instance"):
        return None
    found = await access_on(db, runtime, await _home(db, row), UUID(str(bag["instance"])))
    if found is None:
        return None
    move = (row.result or {}).get("move") or {}
    also = tuple(int(move[k]) for k in ("old", "new") if move.get(k) is not None)
    return Place(found[0], found[1], int(bag["stack"]), str(bag.get("project") or ""), also)


def ours(record: RawStack, place: Place, *also: int) -> bool:
    """The record is this stack: its name, on the environment expected (or one of ``also``)."""
    stack = record.stack
    return same_name(stack.name, place.project) and stack.endpoint_id in (place.endpoint, *also)


# --- suspend -------------------------------------------------------------------------------------


async def suspend(
    runtime: Runtime,
    model: Model,
    row_id: UUID,
    *,
    node_id: UUID | None,
    instance: UUID | None,
    stack_id: int | None,
    key: str,
    pause: Callable[[float], Any],
) -> bool:
    """Suspend the Git updates of the stack of this row, if Portainer has any. True: nothing
    will start the old stack once it is stopped. False: it cannot be said, so nothing may be
    stopped; what was changed is put back once the row's run has ended."""
    if stack_id is None:
        return True
    project = key.split(":", 1)[-1]
    async with read_session(runtime.session_factory) as db:
        row = await _load(db, model, row_id)
        assert row is not None
        found = await access_on(db, runtime, node_id, instance)
        others = [
            (other, rid)
            for other in (StackMigration, Restore)
            for rid in await db.scalars(
                select(other.id).where(
                    other.stack_id == row.stack_id,
                    other.updates_state == PENDING,
                    other.id != row_id,
                )
            )
        ]
    if found is None or runtime.portainer is None:
        return False
    # An earlier run still has the settings to put back: Portainer would show none, and they
    # would come back in the middle of this one.
    for other, rid in others:
        await put_back(runtime, other, rid)
        async with read_session(runtime.session_factory) as db:
            before = await _load(db, other, rid)
            if before is not None and before.updates_state == PENDING:
                return False
    place = Place(found[0], found[1], int(stack_id), project)
    try:
        async with (
            runtime.portainer.write_lock(place.access.id),
            runtime.portainer.client(place.access) as client,
        ):
            return await _suspend(runtime, model, row_id, client, place, instance, pause)
    except PortainerError as err:
        if err.code == "not_found":
            return True  # Portainer has no such stack (any more): nothing there to start it
        log.warning("Git updates of stack %d not suspended: %s", place.stack_id, err.code)
        return False


async def _suspend(
    runtime: Runtime,
    model: Model,
    row_id: UUID,
    client: PortainerClient,
    place: Place,
    instance: UUID | None,
    pause: Callable[[float], Any],
) -> bool:
    record = await client.raw_stack(place.stack_id)
    waited = 0.0
    while record.stack.status == STACK_DEPLOYING:
        if waited >= DEPLOY_WAIT.total_seconds():
            return False
        await pause(2.0)
        waited += 2.0
        record = await client.raw_stack(place.stack_id)
    if not ours(record, place):
        return False
    kinds = kinds_of(record)
    async with runtime.session_factory() as db:
        row = await _load(db, model, row_id, lock=True)
        assert row is not None and runtime.keys is not None
        if not kinds and row.origin_auto_update is None:
            return True
        # Settings saved earlier and not put back yet stay the ones to put back, unless Portainer
        # has some again.
        if row.origin_auto_update is None or record.stack.webhook or _polls_itself(record):
            saved = {
                "auto": record.auto_update,
                "active": record.stack.status != STACK_INACTIVE,
                # The polling of 2.45 belongs to the Git source: only the state stops it.
                "git": record.stack.webhook or not record.git_source_id,
            }
            crypto.seal(runtime.keys.db_secrets, row, COLUMN, json.dumps(saved).encode())
            row.result = {
                **(row.result or {}),
                "updates": {
                    "kinds": kinds,
                    "stack": place.stack_id,
                    "instance": str(instance),
                    "project": place.project,
                },
            }
        row.updates_state = SUSPENDED
        await db.commit()
    return await _pause_record(client, place, record)


def kinds_of(record: RawStack) -> list[str]:
    if record.stack.git is None:
        return []
    return [
        kind
        for kind, on in (("webhook", record.stack.webhook), ("polling", record.stack.polling))
        if on
    ]


def _polls_itself(record: RawStack) -> bool:
    """The interval is the stack's own (before 2.44), not its Git source's."""
    return record.stack.polling and not record.git_source_id


async def _pause_record(client: PortainerClient, place: Place, record: RawStack) -> bool:
    if record.stack.webhook or _polls_itself(record):
        await client.set_auto_update(record, None)
    if record.stack.status != STACK_INACTIVE:
        await client.associate_stack(place.stack_id, place.endpoint, running=False)
    return paused(await client.raw_stack(place.stack_id), place)


def paused(record: RawStack, place: Place) -> bool:
    """Read back: no webhook, and inactive, which is what stops the polling of 2.45 (it still
    shows the interval of the Git source)."""
    return (
        ours(record, place)
        and not record.stack.webhook
        and not _polls_itself(record)
        and record.stack.status == STACK_INACTIVE
    )


async def still_suspended(runtime: Runtime, model: Model, row_id: UUID) -> bool | None:
    """Before the new stack is created: a redeploy that Portainer had begun just before the
    suspension writes the old settings again when it ends. They are suspended once more; False
    when that fails. None: Portainer does not answer."""
    async with read_session(runtime.session_factory) as db:
        row = await _load(db, model, row_id)
        if row is None or row.updates_state != SUSPENDED:
            return True
        place = await place_of(db, runtime, row)
    if place is None or runtime.portainer is None:
        return None
    try:
        async with runtime.portainer.client(place.access) as client:
            record = await client.raw_stack(place.stack_id)
            if paused(record, place):
                return True
            return ours(record, place) and await _pause_record(client, place, record)
    except PortainerError as err:
        if err.code == "not_found":
            return True
        return None if err.code in ("unreachable", "timeout") else False


async def surely_suspended(
    runtime: Runtime, model: Model, row_id: UUID, pause: Callable[[float], Any]
) -> bool | None:
    """:func:`still_suspended`, asked for up to ``SILENT`` while Portainer does not answer.
    None is not a yes: the new stack is not created."""
    waited = 0.0
    while True:
        found = await still_suspended(runtime, model, row_id)
        if found is not None or waited >= SILENT.total_seconds():
            return found
        await pause(SILENT_PAUSE)
        waited += SILENT_PAUSE


# --- put back ------------------------------------------------------------------------------------


async def put_back(runtime: Runtime, model: Model, row_id: UUID) -> None:
    """One attempt for a row in ``restore_pending``; it stays so until Portainer shows the
    settings as they were."""
    async with read_session(runtime.session_factory) as db:
        row = await _load(db, model, row_id)
        if row is None or row.updates_state != PENDING:
            return
        place = await place_of(db, runtime, row)
    if place is None or runtime.portainer is None:
        await _tried(runtime, model, row_id, PENDING)
        return
    # The state is read, and written, under the lock: an attempt that waited for a new
    # suspension of the same stack must not undo it.
    async with runtime.portainer.write_lock(place.access.id):
        async with read_session(runtime.session_factory) as db:
            row = await _load(db, model, row_id)
            if row is None or row.updates_state != PENDING or runtime.keys is None:
                return
            if await runtime.recovery_hold.held(db):
                return
            saved: dict[str, Any] = (
                json.loads(crypto.unseal(runtime.keys.db_secrets, row, COLUMN))
                if row.origin_auto_update is not None
                else {}
            )
        outcome = PENDING
        try:
            async with runtime.portainer.client(place.access) as client:
                outcome = await _put_back(client, place, saved)
        except PortainerError as err:
            if err.code == "not_found":
                outcome = DROPPED
            else:
                log.warning("Git updates of stack %d not put back: %s", place.stack_id, err.code)
        await _tried(runtime, model, row_id, outcome)


async def _tried(runtime: Runtime, model: Model, row_id: UUID, outcome: str) -> None:
    async with runtime.session_factory() as db:
        row = await _load(db, model, row_id, lock=True)
        if row is None or row.updates_state != PENDING:
            return
        bag = bag_of(row)
        bag.pop("next_try", None)
        if outcome == PENDING:
            bag["next_try"] = (utcnow() + RETRY).isoformat()
        else:
            await _done(db, row, outcome)
        row.result = {**(row.result or {}), "updates": bag}
        await db.commit()


async def _put_back(client: PortainerClient, place: Place, saved: dict[str, Any]) -> str:
    record = await client.raw_stack(place.stack_id)
    if not ours(record, place, *place.also):
        return DROPPED  # another stack has the number, or somebody moved this one
    if record.stack.status == STACK_DEPLOYING:
        return PENDING
    wanted = STACK_ACTIVE if saved.get("active", True) else STACK_INACTIVE
    if record.stack.status != wanted or record.stack.endpoint_id != place.endpoint:
        await client.associate_stack(place.stack_id, place.endpoint, running=wanted == STACK_ACTIVE)
        record = await client.raw_stack(place.stack_id)
    auto = dict(saved.get("auto") or {})
    auto.pop("JobID", None)  # a job of Portainer's scheduler that ended with the suspension
    if auto and saved.get("git") and not record.stack.webhook:
        await client.set_auto_update(record, auto)
        record = await client.raw_stack(place.stack_id)
    there = record.auto_update or {}
    fine = (
        ours(record, place)
        and record.stack.status == wanted
        and (not auto.get("Webhook") or bool(there.get("Webhook")))
        and (not auto.get("Interval") or bool(there.get("Interval")))
    )
    return RESTORED if fine else PENDING


async def _done(db: AsyncSession, row: Row, outcome: str) -> None:
    row.updates_state = outcome
    row.origin_auto_update = None
    await audit.record(
        db,
        action=f"portainer.updates_{outcome}",
        target=f"stack:{row.stack_id}",
        detail={"kinds": list(bag_of(row).get("kinds") or [])},
    )


# --- when ----------------------------------------------------------------------------------------


async def _next_state(db: AsyncSession, row: Row) -> str:
    """What a suspended row becomes now that nothing of it runs."""
    if isinstance(row, StackMigration):
        if row.state in _BETWEEN:
            return SUSPENDED
        if row.state == MigrationState.CLOSED.value and row.recreate_route != PORTAINER_MOVE:
            return DROPPED  # Portainer's old stack is deleted, or stays stopped for good
        return PENDING
    if row.switched_at is None:
        # Not while the stack may run on the new node: "start anyway" decides there.
        blocked = (row.result or {}).get("updates_blocked")
        return SUSPENDED if blocked else PENDING
    held = await db.scalar(
        select(StackKeyClaim.id).where(
            StackKeyClaim.restore_id == row.id,
            StackKeyClaim.node_id == row.source_node_id,
            StackKeyClaim.kind == ClaimKind.REMNANT.value,
            StackKeyClaim.closed_at.is_(None),
        )
    )
    # The old stack stays stopped on its node: updates put back would start it there again.
    return SUSPENDED if held else DROPPED


async def due(
    runtime: Runtime,
    model: Model,
    running: Callable[[AsyncSession, Any], Any],
    now: datetime,
) -> list[UUID]:
    """The rows whose updates are to be put back now. A suspended row whose run has ended is
    moved on first; ``running(db, row)`` says that it has not."""
    async with read_session(runtime.session_factory) as db:
        if not await db.scalar(
            select(model.id).where(model.updates_state.in_((SUSPENDED, PENDING))).limit(1)
        ):
            return []
        if await runtime.recovery_hold.held(db):
            return []
        moved: list[UUID] = []
        ready: list[UUID] = []
        rows: Any = await db.scalars(
            select(model).where(model.updates_state.in_((SUSPENDED, PENDING)))
        )
        for row in rows:
            if row.updates_state == SUSPENDED:
                if not await running(db, row) and await _next_state(db, row) != SUSPENDED:
                    moved.append(row.id)
                continue
            at = bag_of(row).get("next_try")
            if at is None or datetime.fromisoformat(str(at)) <= now:
                ready.append(row.id)
    for row_id in moved:
        async with runtime.session_factory() as db:
            found = await _load(db, model, row_id, lock=True)
            if found is None or found.updates_state != SUSPENDED or await running(db, found):
                continue
            state = await _next_state(db, found)
            if state == DROPPED:
                await _done(db, found, DROPPED)
            elif state == PENDING:
                found.updates_state = PENDING
                ready.append(row_id)
            await db.commit()
    return ready


async def retry_now(db: AsyncSession, row: Row) -> bool:
    """ "Try again" of the page: the next sweep asks Portainer."""
    if row.updates_state != PENDING:
        return False
    row.result = {**(row.result or {}), "updates": {**bag_of(row), "next_try": None}}
    return True


__all__ = [
    "DROPPED",
    "PENDING",
    "RESTORED",
    "SUSPENDED",
    "Place",
    "due",
    "ours",
    "place_of",
    "put_back",
    "retry_now",
    "same_name",
    "still_suspended",
    "surely_suspended",
    "suspend",
    "view",
]
