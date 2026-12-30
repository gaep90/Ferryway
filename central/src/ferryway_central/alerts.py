"""Alert hooks: one function per event of the specification, called by the part of the central
that detects the condition, plus the matching "resolved" call for lasting events.

Every hook runs in the caller's transaction (``db``; the caller commits) and only writes rows:
the delivery worker sends the messages (:mod:`ferryway_central.notify`). Hooks are idempotent:
raising an open alert again only counts it, closing a closed one does nothing. Parameters are
names, ids, times and counts: never definitions, variables, passwords or log lines.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Certificate, Node, Stack, User
from ferryway_central.db.models_alerts import Alert, AlertStatus
from ferryway_central.notify import service
from ferryway_central.notify.events import EventId
from ferryway_central.notify.service import close_alert, raise_alert

__all__ = ["close_alert", "raise_alert"]

ROUNDS_KEY = "rounds"


def node_key(node_id: UUID) -> str:
    return f"node:{node_id}"


def stack_key(stack_id: UUID) -> str:
    return f"stack:{stack_id}"


def user_key(user_id: UUID) -> str:
    return f"user:{user_id}"


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="seconds")


# --- nodes and certificates (stage 3, wired) --------------------------------------------------


async def node_unreachable(db: AsyncSession, node: Node, since: datetime) -> Alert:
    """``node`` has been unreachable (no open channel, or no frame for 90 s) for 10 minutes."""
    return await raise_alert(
        db,
        EventId.NODE_UNREACHABLE,
        node_key(node.id),
        {"node": node.name, "since": _iso(since)},
        node_id=node.id,
    )


async def certificate_not_renewed(db: AsyncSession, node: Node, cert: Certificate) -> Alert:
    """The active certificate of ``node`` expires soon and was not renewed."""
    return await raise_alert(
        db,
        EventId.CERTIFICATE_NOT_RENEWED,
        node_key(node.id),
        {"node": node.name, "expires": _iso(cert.not_after), "serial": cert.serial},
        node_id=node.id,
    )


# --- sign-in (stage 2, wired) -------------------------------------------------------------------


async def failed_logins(db: AsyncSession, user: User, failures: int) -> Alert:
    """``user`` was locked after ``failures`` consecutive failed sign-ins."""
    return await raise_alert(
        db, EventId.FAILED_LOGINS, user_key(user.id), {"user": user.username, "failures": failures}
    )


async def signed_in(db: AsyncSession, user_id: UUID) -> bool:
    return await close_alert(db, EventId.FAILED_LOGINS, user_key(user_id))


# --- operations and backups (later stages call these) -----------------------------------------


def _stack_params(stack: Stack, node_name: str | None) -> dict[str, str | None]:
    return {"stack": stack.name, "node": node_name}


async def stack_not_restarted(
    db: AsyncSession,
    stack: Stack,
    node_name: str | None,
    operation_id: UUID | None,
    *,
    container: str | None,
    container_state: str | None,
    reason: str | None = None,
    variant: str | None = None,
    node_id: UUID | None = None,
    migration: dict[str, str | None] | None = None,
) -> Alert:
    """The stack is not up after an operation (most severe event). ``container`` is the
    container that did not come back and ``container_state`` the last state the calling stage
    reports for it (a short fixed word, never log text); specification, backup steps.

    Stage 10 passes ``variant="restore"`` (title ``titleRestore``), a fixed ``reason`` code
    (explained under ``alerts.restoreReasons``) and ``node_id``, the node where the stack
    should run (in a restore to another node it is not yet the stack's node). Phase 2 passes
    ``variant="migration"``, whose codes are explained under ``alerts.migrationReasons``."""
    params: dict[str, Any] = {
        **_stack_params(stack, node_name),
        "operation_id": _id(operation_id),
        "container": container,
        "container_state": container_state,
    }
    if reason is not None:
        params["reason"] = reason
    if variant is not None:
        params["variant"] = variant
    params |= migration or {}
    return await raise_alert(
        db,
        EventId.STACK_NOT_RESTARTED,
        stack_key(stack.id),
        params,
        node_id=node_id or stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def stack_restarted(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.STACK_NOT_RESTARTED, stack_key(stack_id))


HELD_VARIANT = "held"
"""``variant`` of ``stack_running_on_left_node`` while the central is held after a recovery
(stage 11): the stack is left running, not stopped."""


async def stack_running_on_left_node(
    db: AsyncSession,
    stack: Stack,
    node_id: UUID,
    node_name: str | None,
    operation_id: UUID | None,
    *,
    variant: str | None = None,
) -> Alert:
    """Stage 10 (design point 31): a stack a restore moved to another node was found running
    on ``node_id``, the node it left, and is being stopped again (one-shot, high). Variant
    :data:`HELD_VARIANT` (title ``titleHeld``): left running, the central is held after a
    recovery (stage 11)."""
    params: dict[str, Any] = {
        **_stack_params(stack, node_name),
        "operation_id": _id(operation_id),
    }
    if variant is not None:
        params["variant"] = variant
    return await raise_alert(
        db,
        EventId.STACK_RUNNING_ON_LEFT_NODE,
        stack_key(stack.id),
        params,
        node_id=node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


def two_nodes_key(stack_id: UUID, node_id: UUID) -> str:
    return f"{stack_key(stack_id)}:{node_key(node_id)}"


async def stack_running_on_two_nodes(
    db: AsyncSession,
    stack: Stack,
    node_id: UUID,
    node_name: str | None,
    operation_id: UUID | None,
) -> Alert:
    """Stage 10 (design point 31): the stack was found running on ``node_id``, a node it left,
    and the stop there did not succeed (critical, lasting, one per stack and node left). Closed
    by :func:`stack_stopped_on_left_node`, or by the alert worker when an inventory no longer
    shows it running there or the claim on that node is closed."""
    return await raise_alert(
        db,
        EventId.STACK_RUNNING_ON_TWO_NODES,
        two_nodes_key(stack.id, node_id),
        {**_stack_params(stack, node_name), "operation_id": _id(operation_id)},
        node_id=node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def stack_stopped_on_left_node(db: AsyncSession, stack_id: UUID, node_id: UUID) -> bool:
    return await close_alert(
        db, EventId.STACK_RUNNING_ON_TWO_NODES, two_nodes_key(stack_id, node_id)
    )


async def restore_data_failed(
    db: AsyncSession,
    stack: Stack,
    node_id: UUID | None,
    node_name: str | None,
    operation_id: UUID | None,
    targets: Sequence[str] = (),
    *,
    state: str = "running",
) -> Alert:
    """Stage 10 (decision of 11 Dec): an in-place restore failed partway through the write
    (high, lasting, key ``stack:<id>``). ``state``: ``running`` the stack was started again on
    partly restored data; ``unhealthy`` it was started again but is not healthy (variant
    ``unhealthy``); ``stopped`` it was not running and stays stopped on it (variant
    ``stopped``). ``targets`` (the
    volumes and bind paths written) are added to those of the open alert; when they are too
    many or too long to keep whole, ``targets_unknown`` is set and only a restore of every item
    closes the alert (:func:`restore_data_complete`)."""
    existing = await service.find_open(
        db, EventId.RESTORE_DATA_FAILED, stack_key(stack.id), lock=True
    )
    unknown = False
    before: list[str] = []
    if existing is not None:
        kept = existing.params.get("targets")
        if existing.params.get("targets_unknown") or not isinstance(kept, list):
            unknown = True
        else:
            before = [str(t) for t in kept]
    union = sorted({*before, *targets})
    if len(union) > service.MAX_LIST or any(len(t) > service.MAX_TEXT for t in union):
        unknown = True
    return await raise_alert(
        db,
        EventId.RESTORE_DATA_FAILED,
        stack_key(stack.id),
        {
            **_stack_params(stack, node_name),
            "operation_id": _id(operation_id),
            # Always set: a later raise replaces the variant of the open alert.
            "variant": None if state == "running" else state,
            "targets": [] if unknown else union,
            "targets_unknown": unknown,
        },
        node_id=node_id or stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def restore_data_complete(
    db: AsyncSession,
    stack_id: UUID,
    restored: Collection[str] | None = None,
    *,
    every_item: bool = True,
) -> bool:
    """Close the open ``restore_data_failed`` of the stack when a later restore succeeded and
    covers it: ``restored`` None (the stack runs on volumes a restore created), or every
    recorded target written again; with no recorded targets, only a restore of every item."""
    alert = await service.find_open(db, EventId.RESTORE_DATA_FAILED, stack_key(stack_id), lock=True)
    if alert is None:
        return False
    if restored is not None:
        targets = alert.params.get("targets")
        if alert.params.get("targets_unknown") or not isinstance(targets, list):
            covered = every_item
        else:
            covered = {str(t) for t in targets} <= set(restored)
        if not covered:
            return False
    await service.close(db, alert)
    return True


async def backup_failed(
    db: AsyncSession,
    stack: Stack,
    node_name: str | None,
    operation_id: UUID | None,
    reason: str | None = None,
) -> Alert:
    """``reason`` is a fixed failure code (``downtime_limit``...), never a message."""
    return await raise_alert(
        db,
        EventId.BACKUP_FAILED,
        stack_key(stack.id),
        {**_stack_params(stack, node_name), "reason": reason, "operation_id": _id(operation_id)},
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def backup_succeeded(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.BACKUP_FAILED, stack_key(stack_id))


async def copy_incomplete(
    db: AsyncSession, stack: Stack, node_name: str | None, operation_id: UUID | None
) -> Alert:
    return await raise_alert(
        db,
        EventId.COPY_INCOMPLETE,
        stack_key(stack.id),
        {**_stack_params(stack, node_name), "operation_id": _id(operation_id)},
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def copy_complete(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.COPY_INCOMPLETE, stack_key(stack_id))


def repository_key(repository_id: UUID) -> str:
    return f"repository:{repository_id}"


def unknown_copy_key(repository_id: UUID, snapshot: str) -> str:
    return f"repository:{repository_id}:snapshot:{snapshot}"[:255]


CATALOG_VARIANT = "catalog"
PORTAINER_VARIANT = "portainer"
"""``variant`` parameter of an alert about a destination's catalog repository: its texts are the
event's ``titleCatalog`` / ``resolvedCatalog`` (no stack)."""


async def integrity_check_failed(
    db: AsyncSession,
    repository_id: UUID,
    stack: Stack,
    destination_name: str,
    operation_id: UUID | None = None,
    *,
    reason: str | None = None,
    num_errors: int | None = None,
) -> Alert:
    """``reason`` is a fixed code (``check_errors``, ``repository_missing``,
    ``password_mismatch``, ``check_aborted``, ``copy_missing``); ``num_errors`` the number of
    errors or missing copies, when known (stage 9)."""
    return await raise_alert(
        db,
        EventId.INTEGRITY_CHECK_FAILED,
        repository_key(repository_id),
        {
            "stack": stack.name,
            "destination": destination_name,
            "reason": reason,
            "num_errors": num_errors,
            "operation_id": _id(operation_id),
        },
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def integrity_check_passed(db: AsyncSession, repository_id: UUID) -> bool:
    return await close_alert(db, EventId.INTEGRITY_CHECK_FAILED, repository_key(repository_id))


async def catalog_check_failed(
    db: AsyncSession,
    destination_id: UUID,
    destination_name: str,
    operation_id: UUID | None = None,
    *,
    reason: str | None = None,
    num_errors: int | None = None,
) -> Alert:
    """The integrity check of a destination's catalog repository failed (stage 9): the same
    event, keyed by the destination, with no stack."""
    return await raise_alert(
        db,
        EventId.INTEGRITY_CHECK_FAILED,
        catalog_key(str(destination_id)),
        {
            "stack": None,
            "destination": destination_name,
            "variant": CATALOG_VARIANT,
            "reason": reason,
            "num_errors": num_errors,
            "operation_id": _id(operation_id),
        },
        operation_id=operation_id,
    )


async def catalog_check_passed(db: AsyncSession, destination_id: UUID) -> bool:
    return await close_alert(db, EventId.INTEGRITY_CHECK_FAILED, catalog_key(str(destination_id)))


async def portainer_check_failed(
    db: AsyncSession,
    instance_id: UUID,
    instance_name: str,
    destination_id: UUID,
    destination_name: str,
    operation_id: UUID | None = None,
    *,
    reason: str | None = None,
    num_errors: int | None = None,
) -> Alert:
    """The same event for the configuration backups of a Portainer instance (phase 2)."""
    return await raise_alert(
        db,
        EventId.INTEGRITY_CHECK_FAILED,
        portainer_backup_key(instance_id, destination_id),
        {
            "stack": None,
            "portainer": instance_name,
            "destination": destination_name,
            "variant": PORTAINER_VARIANT,
            "reason": reason,
            "num_errors": num_errors,
            "operation_id": _id(operation_id),
        },
        operation_id=operation_id,
    )


async def portainer_check_passed(db: AsyncSession, instance_id: UUID, destination_id: UUID) -> bool:
    return await close_alert(
        db, EventId.INTEGRITY_CHECK_FAILED, portainer_backup_key(instance_id, destination_id)
    )


async def restore_test_failed(
    db: AsyncSession,
    stack: Stack,
    operation_id: UUID | None = None,
    *,
    reason: str | None = None,
) -> Alert:
    return await raise_alert(
        db,
        EventId.RESTORE_TEST_FAILED,
        stack_key(stack.id),
        {"stack": stack.name, "reason": reason, "operation_id": _id(operation_id)},
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def restore_test_passed(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.RESTORE_TEST_FAILED, stack_key(stack_id))


async def second_copy_failed(
    db: AsyncSession, stack: Stack, destination_name: str, reason: str | None
) -> Alert:
    """A copy has been missing on the stack's second destination for a day (phase 3)."""
    return await raise_alert(
        db,
        EventId.SECOND_COPY_FAILED,
        stack_key(stack.id),
        {"stack": stack.name, "destination": destination_name, "reason": reason},
        node_id=stack.node_id,
        stack_id=stack.id,
    )


async def second_copy_done(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.SECOND_COPY_FAILED, stack_key(stack_id))


async def unknown_copy(
    db: AsyncSession,
    repository_id: UUID,
    stack: Stack,
    destination_name: str,
    snapshot: str,
) -> Alert:
    """A snapshot that is not in the catalog. Closed by an administrator. One alert (and one
    message) per snapshot: each unknown copy may be a forged one (specification, threats).

    Closing it by hand acknowledges that snapshot: while a closed alert of the same snapshot
    closed by an administrator is kept (alert retention, 90 days by default), a later scan
    (also after a restart) raises nothing and returns that alert."""
    key = unknown_copy_key(repository_id, snapshot)
    acknowledged = await db.scalar(
        select(Alert)
        .where(
            Alert.event == EventId.UNKNOWN_COPY.value,
            Alert.key == key,
            Alert.status == AlertStatus.CLOSED.value,
            Alert.closed_by.not_in((service.SYSTEM, service.GONE)),
        )
        .order_by(Alert.closed_at.desc())
        .limit(1)
    )
    if acknowledged is not None and await service.find_open(db, EventId.UNKNOWN_COPY, key) is None:
        return acknowledged
    return await raise_alert(
        db,
        EventId.UNKNOWN_COPY,
        key,
        {"stack": stack.name, "destination": destination_name, "snapshot": snapshot},
        node_id=stack.node_id,
        stack_id=stack.id,
    )


async def unknown_copy_closed(db: AsyncSession, repository_id: UUID, snapshot: str) -> bool:
    """The unknown snapshot was acknowledged or deleted on the repository page, or is gone
    from the repository (stage 9): its alert closes as resolved. A closed alert of this kind
    is not an administrator's acknowledgement (:func:`unknown_copy`): stage 9 keeps that state
    in its own table."""
    return await close_alert(db, EventId.UNKNOWN_COPY, unknown_copy_key(repository_id, snapshot))


async def destination_almost_full(
    db: AsyncSession, destination_id: UUID, name: str, free_bytes: int
) -> Alert:
    return await raise_alert(
        db,
        EventId.DESTINATION_ALMOST_FULL,
        f"destination:{destination_id}",
        {"destination": name, "free_bytes": free_bytes},
    )


async def destination_space_ok(db: AsyncSession, destination_id: UUID) -> bool:
    return await close_alert(db, EventId.DESTINATION_ALMOST_FULL, f"destination:{destination_id}")


# --- catalog copy (stage 11, wired) ---------------------------------------------------------


def catalog_key(target_key: str) -> str:
    """One alert per catalog target (the destination id); ``catalog`` for a failure before any
    target was tried (the database could not be exported)."""
    return f"catalog:{target_key}"[:255] if target_key else "catalog"


async def catalog_copy_failed(
    db: AsyncSession, target_key: str, destination_name: str | None, reason: str | None
) -> Alert:
    """The catalog copy to one destination failed (``reason`` is a fixed code)."""
    return await raise_alert(
        db,
        EventId.CATALOG_COPY_FAILED,
        catalog_key(target_key),
        {"destination": destination_name or None, "reason": reason},
    )


async def catalog_copy_written(db: AsyncSession, target_key: str) -> bool:
    return await close_alert(db, EventId.CATALOG_COPY_FAILED, catalog_key(target_key))


# --- Portainer configuration backup (phase 2) ------------------------------------------------


def portainer_backup_key(instance_id: UUID, destination_id: UUID | None) -> str:
    """One alert per destination of an instance; without a destination for a run that got no
    good archive from Portainer."""
    key = f"portainer:{instance_id}"
    return f"{key}:{destination_id}" if destination_id is not None else key


async def portainer_backup_failed(
    db: AsyncSession,
    instance_id: UUID,
    instance_name: str,
    reason: str,
    *,
    destination_id: UUID | None = None,
    destination_name: str | None = None,
    operation_id: UUID | None = None,
) -> Alert:
    """``reason`` is one of ``portainer.backup.FAILURE_CODES``."""
    return await raise_alert(
        db,
        EventId.PORTAINER_BACKUP_FAILED,
        portainer_backup_key(instance_id, destination_id),
        {
            "portainer": instance_name,
            "destination": destination_name,
            "reason": reason,
            "operation_id": _id(operation_id),
        },
        operation_id=operation_id,
    )


async def portainer_backup_written(
    db: AsyncSession, instance_id: UUID, destination_id: UUID | None
) -> bool:
    return await close_alert(
        db, EventId.PORTAINER_BACKUP_FAILED, portainer_backup_key(instance_id, destination_id)
    )


async def portainer_backups_unwatched(
    db: AsyncSession, instances: Collection[UUID], destinations: Collection[UUID]
) -> list[str]:
    """Keys of the open alerts of instances and destinations other than these (the backup was
    switched off, the instance or the destination removed)."""
    kept_instances = {str(i) for i in instances}
    kept_destinations = {str(d) for d in destinations}
    out = []
    for key in await service.open_keys(db, EventId.PORTAINER_BACKUP_FAILED):
        _, instance, *destination = key.split(":")
        if instance not in kept_instances or not kept_destinations.issuperset(destination):
            out.append(key)
    return out


async def portainer_backup_gone(db: AsyncSession, key: str) -> None:
    """Close, as "no longer monitored", an alert of :func:`portainer_backups_unwatched`."""
    await close_alert(db, EventId.PORTAINER_BACKUP_FAILED, key, gone=True)


def portainer_elsewhere_key(stack_id: UUID, node_id: UUID) -> str:
    return f"stack:{stack_id}:{node_id}"


async def portainer_elsewhere_open(db: AsyncSession) -> dict[str, UUID]:
    """The old node of every open notice, by key."""
    keys = await service.open_keys(db, EventId.PORTAINER_STACK_ELSEWHERE)
    return {key: UUID(key.rsplit(":", 1)[1]) for key in keys}


async def portainer_stack_elsewhere(
    db: AsyncSession, stack: Stack, old_node: Node, instance_name: str, portainer_stack_id: int
) -> Alert:
    """Portainer has the stack on ``old_node``, which it left."""
    return await raise_alert(
        db,
        EventId.PORTAINER_STACK_ELSEWHERE,
        portainer_elsewhere_key(stack.id, old_node.id),
        {
            "stack": stack.name,
            "node": old_node.name,
            "portainer": instance_name,
            "portainer_stack_id": portainer_stack_id,
        },
        node_id=stack.node_id,
        stack_id=stack.id,
    )


async def portainer_stack_not_elsewhere(db: AsyncSession, key: str, *, gone: bool = False) -> bool:
    return await close_alert(db, EventId.PORTAINER_STACK_ELSEWHERE, key, gone=gone)


# --- recovery hold (stage 11, owner decision of 11 Dec) -------------------------------------


RECOVERY_KEY = "recovery"


async def recovery_hold(db: AsyncSession, since: str, *, reraise: bool = True) -> Alert | None:
    """The central was rebuilt from a catalog copy and stays suspended until an administrator
    confirms that the old central is off (``since``: ISO time of the restore). With
    ``reraise=False`` an alert already open is left as it is (not counted again)."""
    if not reraise and RECOVERY_KEY in await service.open_keys(db, EventId.RECOVERY_HOLD):
        return None
    return await raise_alert(db, EventId.RECOVERY_HOLD, RECOVERY_KEY, {"since": since or None})


async def recovery_hold_released(db: AsyncSession) -> bool:
    return await close_alert(db, EventId.RECOVERY_HOLD, RECOVERY_KEY)


# --- rounds (stage 8, wired through notify.schedule_hooks) -----------------------------------


async def round_skipped(db: AsyncSession, round_name: str, planned_at: datetime) -> Alert:
    """A round run that did not start: its time came while the central was off or stalled,
    while the rounds were held after a recovery, or it could not start (stage 8 design,
    Resolved 23). One alert lists every skipped round while the problem lasts (stage 6
    design, resolved item 4)."""
    entry = f"{round_name} ({_iso(planned_at)})"
    # Appended under the alert's row lock: parallel calls lose no round.
    return await raise_alert(db, EventId.ROUND_SKIPPED, ROUNDS_KEY, append={"rounds": [entry]})


async def rounds_on_time(db: AsyncSession) -> bool:
    return await close_alert(db, EventId.ROUND_SKIPPED, ROUNDS_KEY)


async def stacks_skipped_node_unreachable(
    db: AsyncSession, node: Node, stack_names: list[str]
) -> Alert:
    return await raise_alert(
        db,
        EventId.STACK_SKIPPED_NODE_UNREACHABLE,
        node_key(node.id),
        {"node": node.name, "stacks": stack_names},
        node_id=node.id,
    )


async def node_back_for_rounds(db: AsyncSession, node_id: UUID) -> bool:
    return await close_alert(db, EventId.STACK_SKIPPED_NODE_UNREACHABLE, node_key(node_id))


ROUND_OUTCOMES = {
    "succeeded": "succeeded",
    "incomplete": "failed",
    "failed": "failed",
    "unknown": "failed",
    "skipped": "skipped",
    "cancelled": "skipped",
}
"""Outcome of a stack in a round -> the group it is listed in (as the counts: an incomplete
copy makes the round not successful, owner decision of 11 Dec; ``unknown`` counts as failed,
``cancelled`` as skipped, stage 8 design)."""


@dataclass(frozen=True)
class RoundStack:
    """One stack of a finished round: its name, how long its backup took, how long the
    stack was stopped (seconds) and its outcome (a key of :data:`ROUND_OUTCOMES`)."""

    name: str
    duration_s: int
    downtime_s: int
    outcome: str


async def round_summary(
    db: AsyncSession,
    round_name: str,
    *,
    succeeded: int,
    failed: int,
    skipped: int,
    duration_s: int,
    stacks: Sequence[RoundStack] = (),
) -> Alert:
    """End of round summary (one-shot, informative): counts, round duration and the stacks
    that succeeded, failed and were skipped, each with duration and downtime (specification,
    "riepilogo"). An unknown outcome is listed as failed."""
    groups: dict[str, list[str]] = {"succeeded": [], "failed": [], "skipped": []}
    for s in stacks:
        entry = f"{s.name} ({s.duration_s} s / {s.downtime_s} s)"
        groups[ROUND_OUTCOMES.get(s.outcome, "failed")].append(entry)
    return await raise_alert(
        db,
        EventId.ROUND_SUMMARY,
        f"round:{round_name}",
        {
            "round": round_name,
            "succeeded": succeeded,
            "failed": failed,
            "skipped": skipped,
            "duration_s": duration_s,
            "stacks_succeeded": groups["succeeded"],
            "stacks_failed": groups["failed"],
            "stacks_skipped": groups["skipped"],
        },
    )


async def stack_scheduled(db: AsyncSession, stack: Stack, node: Node, schedule: str) -> Alert:
    """A new stack joined the schedule of its node by itself."""
    return await raise_alert(
        db,
        EventId.STACK_SCHEDULED,
        f"stack:{stack.id}",
        {"stack": stack.name, "node": node.name, "schedule": schedule},
        node_id=node.id,
        stack_id=stack.id,
    )


async def stack_needs_choice(
    db: AsyncSession, stack: Stack, node: Node, schedule: str, reason: str
) -> Alert:
    """A new stack was left out of the schedule of its node: stopping it cuts others off."""
    return await raise_alert(
        db,
        EventId.STACK_NEEDS_CHOICE,
        f"stack:{stack.id}",
        {"stack": stack.name, "node": node.name, "schedule": schedule, "reason": reason},
        node_id=node.id,
        stack_id=stack.id,
    )


# --- agents and migrations -------------------------------------------------------------------


async def agent_outdated(db: AsyncSession, node: Node, version: str, reason: str | None) -> Alert:
    """The agent needs someone (phase 3): ``reason`` is why it did not update by itself."""
    return await raise_alert(
        db,
        EventId.AGENT_OUTDATED,
        node_key(node.id),
        {"node": node.name, "version": version, "reason": reason},
        node_id=node.id,
    )


async def agent_up_to_date(db: AsyncSession, node_id: UUID) -> bool:
    return await close_alert(db, EventId.AGENT_OUTDATED, node_key(node_id))


async def migration_waiting(
    db: AsyncSession, migration: dict[str, str | None], stack: Stack
) -> Alert:
    """``migration``, here and below: ``migration_id``, ``from_node`` and ``to_node`` (names)."""
    return await raise_alert(
        db,
        EventId.MIGRATION_WAITING,
        f"migration:{migration['migration_id']}",
        {"stack": stack.name, **migration},
        stack_id=stack.id,
    )


async def migration_rolled_back(
    db: AsyncSession,
    migration: dict[str, str | None],
    stack: Stack,
    node_id: UUID | None,
    node_name: str | None,
    reason: str,
) -> Alert:
    """Phase 2: the switch of a migration failed and the stack runs on its old node again
    (one-shot, high); ``reason`` is a failure code of the migration."""
    return await raise_alert(
        db,
        EventId.MIGRATION_ROLLED_BACK,
        f"migration:{migration['migration_id']}",
        {**_stack_params(stack, node_name), "reason": reason, **migration},
        node_id=node_id,
        stack_id=stack.id,
    )


async def migration_settled(db: AsyncSession, migration_id: UUID) -> bool:
    return await close_alert(db, EventId.MIGRATION_WAITING, f"migration:{migration_id}")


def _id(value: UUID | None) -> str | None:
    return str(value) if value else None
