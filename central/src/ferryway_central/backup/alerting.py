"""Alert hooks of the backup (stage 6). The alerts stage (7) is built in parallel and owns
:mod:`ferryway_central.alerts`; the backup calls only this interface, and the integrator
plugs the real alerts in as ``Runtime.backup_alerts``. The default only logs. Each hook is
called once per condition (callers make sure of it). Arguments are ids, names and short codes:
never secrets or definition text."""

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


class Severity:
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class BackupAlerts(Protocol):
    def operation_unknown(self, op: OperationRef, since: datetime) -> None:
        """The node has not reported the outcome for an hour (warning)."""
        ...

    def backup_failed(self, op: OperationRef, reason: str, stack_touched: bool) -> None:
        """A backup failed (error)."""
        ...

    def copy_incomplete(self, op: OperationRef, unreadable_count: int) -> None:
        """The copy was written but some files could not be read (warning)."""
        ...

    def stack_not_restarted(self, op: OperationRef, containers: list[str]) -> None:
        """The stack did not come back healthy after the backup (critical, the most severe)."""
        ...

    def unknown_copy(self, repository_id: UUID, snapshot_id: str, operation_tag: str) -> None:
        """A data snapshot whose operation the catalog does not know (warning)."""
        ...


def _name(op: OperationRef) -> str:
    return f"stack {op.stack_name or op.stack_id} on node {op.node_name or op.node_id}"


class LogAlerts:
    """Default hooks: a log line per alert (TODO(stage 7): real alerts)."""

    def operation_unknown(self, op: OperationRef, since: datetime) -> None:
        log.warning(
            "backup %s of %s: outcome unknown since %s; the node has not reported",
            op.operation_id,
            _name(op),
            since.isoformat(timespec="seconds"),
        )

    def backup_failed(self, op: OperationRef, reason: str, stack_touched: bool) -> None:
        log.error(
            "backup %s of %s failed (%s; stack %s)",
            op.operation_id,
            _name(op),
            reason,
            "was stopped" if stack_touched else "not touched",
        )

    def copy_incomplete(self, op: OperationRef, unreadable_count: int) -> None:
        log.warning(
            "backup %s of %s: copy incomplete, %d files not readable",
            op.operation_id,
            _name(op),
            unreadable_count,
        )

    def stack_not_restarted(self, op: OperationRef, containers: list[str]) -> None:
        log.critical(
            "backup %s of %s: the stack is not healthy after the restart (%s)",
            op.operation_id,
            _name(op),
            ", ".join(containers[:20]) or "no container reported",
        )

    def unknown_copy(self, repository_id: UUID, snapshot_id: str, operation_tag: str) -> None:
        log.warning(
            "repository %s holds data snapshot %s of an unknown operation (%s)",
            repository_id,
            snapshot_id[:12],
            operation_tag[:64],
        )


__all__ = ["BackupAlerts", "LogAlerts", "OperationRef", "Severity"]
