"""Alert hooks of the migration (stage 7 adapter: :mod:`ferryway_central.notify.migration_hooks`).

The service awaits them after its own transaction is committed. A hook never raises.
"""

import logging
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MigrationRef:
    migration_id: UUID
    stack_id: UUID
    stack_name: str | None
    node_id: UUID | None
    node_name: str | None
    operation_id: UUID | None = None
    from_node: str | None = None
    to_node: str | None = None


NOT_RESTARTED_REASONS = frozenset(
    {
        "origin_not_healthy",  # the rollback's start on the old node
        "return_not_healthy",  # "back to the old node"
        "rollback_blocked",
        "portainer_deploy_unknown",
        "stop_outcome_unknown",
        "start_origin_not_healthy",  # "Start on the old node" by an administrator
        "return_stop_unknown",  # the return's stop on the new node, closed by an administrator
        "arrival_not_healthy",  # a start on the new node (the return's way back, start_new)
        "origin_waiting",  # the start on the old node waits for the node to connect
        "arrival_waiting",  # the same on the new node
        "recovery_hold",  # a step closed by a catalog recovery with the stack stopped
    }
)
"""Reason codes of ``stack_not_restarted``, each with its own text (``alerts.migrationReasons``
in the web catalogs)."""


class MigrationAlerts(Protocol):
    async def rolled_back(self, ref: MigrationRef, reason: str) -> None:
        """A switch rolled back and the stack runs on the old node again (high, one-shot)."""

    async def stack_not_restarted(
        self, ref: MigrationRef, containers: list[str], reason: str
    ) -> None:
        """Critical, variant ``migration``; ``reason`` is one of :data:`NOT_RESTARTED_REASONS`."""

    async def stack_restarted(self, ref: MigrationRef) -> None: ...

    async def waiting(self, ref: MigrationRef) -> None:
        """``pending_confirmation`` for 7 days (``migration_waiting``, low, lasting)."""

    async def settled(self, ref: MigrationRef) -> None:
        """Confirmed or returned: closes ``migration_waiting``."""


class LogMigrationAlerts:
    """Default until stage 7 is wired: log lines only."""

    async def rolled_back(self, ref: MigrationRef, reason: str) -> None:
        log.warning("migration %s rolled back (%s)", ref.migration_id, reason)

    async def stack_not_restarted(
        self, ref: MigrationRef, containers: list[str], reason: str
    ) -> None:
        log.error("migration %s: stack not running (%s)", ref.migration_id, reason)

    async def stack_restarted(self, ref: MigrationRef) -> None:
        log.info("migration %s: stack running again", ref.migration_id)

    async def waiting(self, ref: MigrationRef) -> None:
        log.warning("migration %s waits for its confirmation", ref.migration_id)

    async def settled(self, ref: MigrationRef) -> None:
        return None
