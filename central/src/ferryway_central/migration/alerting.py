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


class MigrationAlerts(Protocol):
    async def rolled_back(self, ref: MigrationRef, reason: str) -> None:
        """A switch rolled back and the stack runs on the old node again (high, one-shot)."""

    async def stack_not_restarted(
        self, ref: MigrationRef, containers: list[str], reason: str
    ) -> None:
        """Critical, variant ``migration``: ``rollback_blocked``, ``origin_not_healthy``..."""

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
