"""Alert hooks of the backup (stage 6). The backup calls only this interface; the
application plugs the stage 7 alerts in as ``Runtime.backup_alerts``
(:mod:`ferryway_central.notify.backup_hooks`). The default only logs. Each hook is called once
per condition (callers make sure of it; the alert store deduplicates anyway). Arguments are
ids, names and short codes: never secrets or definition text."""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class OperationRef:
    operation_id: UUID
    stack_id: UUID | None
    stack_name: str | None
    node_id: UUID
    node_name: str | None


class BackupAlerts(Protocol):
    """Called after the caller's transaction is committed (never inside it). Severities are
    the specification's, in :mod:`ferryway_central.notify.events`."""

    async def operation_unknown(self, op: OperationRef, since: datetime) -> None:
        """The node has not reported the outcome for an hour."""
        ...

    async def backup_failed(self, op: OperationRef, reason: str, stack_touched: bool) -> None:
        """A backup failed; ``reason`` is a fixed failure code."""
        ...

    async def copy_incomplete(self, op: OperationRef, unreadable_count: int) -> None:
        """The copy was written but some files could not be read."""
        ...

    async def stack_not_restarted(
        self, op: OperationRef, containers: list[tuple[str, str]]
    ) -> None:
        """The stack did not come back healthy after the backup (the most severe event).
        ``containers``: name and last state (Docker status or health word) of each container
        that is not up."""
        ...

    async def unknown_copy(self, repository_id: UUID, snapshot_id: str, operation_tag: str) -> None:
        """A snapshot the catalog does not know. ``snapshot_id`` and ``operation_tag`` come from
        the repository, which a node can write: never trusted as text."""
        ...

    async def backup_succeeded(self, op: OperationRef) -> None:
        """The backup of the stack succeeded: "backup failed" is resolved."""
        ...

    async def stack_restarted(self, op: OperationRef) -> None:
        """The backup stopped the stack and it is up again: "not restarted" is resolved."""
        ...

    async def copy_complete(self, op: OperationRef) -> None:
        """The backup wrote a complete copy: "copy incomplete" is resolved."""
        ...


def _name(op: OperationRef) -> str:
    return f"stack {op.stack_name or op.stack_id} on node {op.node_name or op.node_id}"


class LogAlerts:
    """Hooks that only log (used when no alert store is plugged in, for example in tests)."""

    async def operation_unknown(self, op: OperationRef, since: datetime) -> None:
        log.warning(
            "backup %s of %s: outcome unknown since %s; the node has not reported",
            op.operation_id,
            _name(op),
            since.isoformat(timespec="seconds"),
        )

    async def backup_failed(self, op: OperationRef, reason: str, stack_touched: bool) -> None:
        log.error(
            "backup %s of %s failed (%s; stack %s)",
            op.operation_id,
            _name(op),
            reason,
            "was stopped" if stack_touched else "not touched",
        )

    async def copy_incomplete(self, op: OperationRef, unreadable_count: int) -> None:
        log.warning(
            "backup %s of %s: copy incomplete, %d files not readable",
            op.operation_id,
            _name(op),
            unreadable_count,
        )

    async def stack_not_restarted(
        self, op: OperationRef, containers: list[tuple[str, str]]
    ) -> None:
        log.critical(
            "backup %s of %s: the stack is not healthy after the restart (%s)",
            op.operation_id,
            _name(op),
            ", ".join(name for name, _ in containers[:20]) or "no container reported",
        )

    async def unknown_copy(self, repository_id: UUID, snapshot_id: str, operation_tag: str) -> None:
        log.warning(
            "repository %s holds snapshot %r of an unknown operation",
            repository_id,
            snapshot_id[:12],
        )

    async def backup_succeeded(self, op: OperationRef) -> None:
        return None

    async def stack_restarted(self, op: OperationRef) -> None:
        return None

    async def copy_complete(self, op: OperationRef) -> None:
        return None


__all__ = ["BackupAlerts", "LogAlerts", "OperationRef"]
