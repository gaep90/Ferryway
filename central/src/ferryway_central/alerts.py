"""Alert hooks: one function per event of the specification, called by the part of the central
that detects the condition, plus the matching "resolved" call for lasting events.

Every hook runs in the caller's transaction (``db``; the caller commits) and only writes rows:
the delivery worker sends the messages (:mod:`ferryway_central.notify`). Hooks are idempotent:
raising an open alert again only counts it, closing a closed one does nothing. Parameters are
names, ids, times and counts: never definitions, variables, passwords or log lines.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Certificate, Node, Stack, User
from ferryway_central.db.models_alerts import Alert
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


async def node_reachable(db: AsyncSession, node_id: UUID) -> bool:
    return await close_alert(db, EventId.NODE_UNREACHABLE, node_key(node_id))


async def certificate_not_renewed(db: AsyncSession, node: Node, cert: Certificate) -> Alert:
    """The active certificate of ``node`` expires soon and was not renewed."""
    return await raise_alert(
        db,
        EventId.CERTIFICATE_NOT_RENEWED,
        node_key(node.id),
        {"node": node.name, "expires": _iso(cert.not_after), "serial": cert.serial},
        node_id=node.id,
    )


async def certificate_renewed(db: AsyncSession, node_id: UUID) -> bool:
    return await close_alert(db, EventId.CERTIFICATE_NOT_RENEWED, node_key(node_id))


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
) -> Alert:
    """The stack is not up after an operation (most severe event). ``container`` is the
    container that did not come back and ``container_state`` the last state the calling stage
    reports for it (a short fixed word, never log text); specification, backup steps."""
    return await raise_alert(
        db,
        EventId.STACK_NOT_RESTARTED,
        stack_key(stack.id),
        {
            **_stack_params(stack, node_name),
            "operation_id": _id(operation_id),
            "container": container,
            "container_state": container_state,
        },
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def stack_restarted(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.STACK_NOT_RESTARTED, stack_key(stack_id))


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


async def integrity_check_failed(
    db: AsyncSession,
    repository_id: UUID,
    stack: Stack,
    destination_name: str,
    operation_id: UUID | None = None,
) -> Alert:
    return await raise_alert(
        db,
        EventId.INTEGRITY_CHECK_FAILED,
        f"repository:{repository_id}",
        {"stack": stack.name, "destination": destination_name, "operation_id": _id(operation_id)},
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def integrity_check_passed(db: AsyncSession, repository_id: UUID) -> bool:
    return await close_alert(db, EventId.INTEGRITY_CHECK_FAILED, f"repository:{repository_id}")


async def restore_test_failed(
    db: AsyncSession, stack: Stack, operation_id: UUID | None = None
) -> Alert:
    return await raise_alert(
        db,
        EventId.RESTORE_TEST_FAILED,
        stack_key(stack.id),
        {"stack": stack.name, "operation_id": _id(operation_id)},
        node_id=stack.node_id,
        stack_id=stack.id,
        operation_id=operation_id,
    )


async def restore_test_passed(db: AsyncSession, stack_id: UUID) -> bool:
    return await close_alert(db, EventId.RESTORE_TEST_FAILED, stack_key(stack_id))


async def unknown_copy(
    db: AsyncSession,
    repository_id: UUID,
    stack: Stack,
    destination_name: str,
    snapshot: str,
) -> Alert:
    """A snapshot that is not in the catalog. Closed by an administrator. One alert (and one
    message) per snapshot: each unknown copy may be a forged one (specification, threats)."""
    return await raise_alert(
        db,
        EventId.UNKNOWN_COPY,
        f"repository:{repository_id}:snapshot:{snapshot}",
        {"stack": stack.name, "destination": destination_name, "snapshot": snapshot},
        node_id=stack.node_id,
        stack_id=stack.id,
    )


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


# --- rounds (scheduling stage calls these) -------------------------------------------------------


async def round_skipped(db: AsyncSession, round_name: str, planned_at: datetime) -> Alert:
    """A round whose time came while the central was off. One alert lists every skipped round
    while the problem lasts (stage 6 design, resolved item 4)."""
    entry = f"{round_name} ({_iso(planned_at)})"
    existing = await service.find_open(db, EventId.ROUND_SKIPPED, ROUNDS_KEY)
    rounds = [*(existing.params.get("rounds", []) if existing else []), entry]
    return await raise_alert(
        db, EventId.ROUND_SKIPPED, ROUNDS_KEY, {"rounds": rounds[-service.MAX_LIST :]}
    )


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


@dataclass(frozen=True)
class RoundStack:
    """One stack of a finished round: its name, how long its backup took and how long the
    stack was stopped (seconds)."""

    name: str
    duration_s: int
    downtime_s: int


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
    """End of round summary (one-shot, informative): counts, round duration and, per stack,
    duration and downtime (specification, "riepilogo")."""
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
            "stacks": [f"{s.name} ({s.duration_s} s / {s.downtime_s} s)" for s in stacks],
        },
    )


# --- agents and migrations -------------------------------------------------------------------


async def agent_outdated(db: AsyncSession, node: Node, version: str) -> Alert:
    return await raise_alert(
        db,
        EventId.AGENT_OUTDATED,
        node_key(node.id),
        {"node": node.name, "version": version},
        node_id=node.id,
    )


async def agent_up_to_date(db: AsyncSession, node_id: UUID) -> bool:
    return await close_alert(db, EventId.AGENT_OUTDATED, node_key(node_id))


async def migration_waiting(db: AsyncSession, migration_id: UUID, stack: Stack) -> Alert:
    return await raise_alert(
        db,
        EventId.MIGRATION_WAITING,
        f"migration:{migration_id}",
        {"stack": stack.name},
        stack_id=stack.id,
    )


async def migration_settled(db: AsyncSession, migration_id: UUID) -> bool:
    return await close_alert(db, EventId.MIGRATION_WAITING, f"migration:{migration_id}")


def _id(value: UUID | None) -> str | None:
    return str(value) if value else None
