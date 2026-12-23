"""The phase 2 migration alert interface
(:class:`ferryway_central.migration.alerting.MigrationAlerts`) on top of the stage 7 alert
store, as :mod:`.restore_hooks` does for the restore.

=========================  ===================================================  ========
Hook                       Stage 7 event                                        Severity
=========================  ===================================================  ========
``rolled_back``            ``migration_rolled_back`` (one-shot), key            high
                           ``migration:<id>``, ``reason`` code
``stack_not_restarted``    ``stack_not_restarted``, key ``stack:<id>``,         critical
                           variant ``migration``, ``reason`` code
``stack_restarted``        closes it                                            -
``waiting``                ``migration_waiting``, key ``migration:<id>``        low
``settled``                closes it                                            -
=========================  ===================================================  ========

Each hook opens a short write transaction of its own and never raises.
"""

import logging
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import alerts
from ferryway_central.db.models import Stack
from ferryway_central.migration.alerting import MigrationRef
from ferryway_central.notify.backup_hooks import safe_code

log = logging.getLogger(__name__)


def _of(ref: MigrationRef) -> dict[str, str | None]:
    """The migration in an alert's params: its page, and the two nodes by name."""
    return {
        "migration_id": str(ref.migration_id),
        "from_node": ref.from_node,
        "to_node": ref.to_node,
    }


class AlertMigrationHooks:
    """``Runtime.migration_alerts`` once stage 7 is in (set by the application)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def _write(self, what: str, action: Callable[[AsyncSession], Awaitable[object]]) -> None:
        try:
            async with self._session_factory.begin() as db:
                await action(db)
        except Exception as err:  # an alert never breaks the migration
            log.error("could not record the %s alert (%s)", what, type(err).__name__)

    async def rolled_back(self, ref: MigrationRef, reason: str) -> None:
        code = safe_code(reason)

        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is not None:
                await alerts.migration_rolled_back(
                    db, _of(ref), stack, ref.node_id, ref.node_name, code
                )

        await self._write("migration rolled back", action)

    async def stack_not_restarted(
        self, ref: MigrationRef, containers: list[str], reason: str
    ) -> None:
        code = safe_code(reason)

        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is None:
                return
            await alerts.stack_not_restarted(
                db,
                stack,
                ref.node_name,
                ref.operation_id,
                container=None,
                container_state=None,
                reason=code,
                variant="migration",
                node_id=ref.node_id,
                migration=_of(ref),
            )

        await self._write("stack not restarted", action)

    async def stack_restarted(self, ref: MigrationRef) -> None:
        stack_id = ref.stack_id
        await self._write("stack not restarted", lambda db: alerts.stack_restarted(db, stack_id))

    async def waiting(self, ref: MigrationRef) -> None:
        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is not None:
                await alerts.migration_waiting(db, _of(ref), stack)

        await self._write("migration waiting", action)

    async def settled(self, ref: MigrationRef) -> None:
        mid = ref.migration_id
        await self._write("migration waiting", lambda db: alerts.migration_settled(db, mid))


__all__ = ["AlertMigrationHooks"]
