"""The stage 10 restore alert interface (:class:`ferryway_central.restores.alerting.RestoreAlerts`)
on top of the stage 7 alert store.

The restore awaits these hooks after its own transaction is committed; each hook opens a short
write transaction of its own, so an alert never holds the restore's rows. A failure to record an
alert is logged (error type only) and never changes the restore.

=================================  ==========================================  ========
Hook                               Stage 7 event                               Severity
=================================  ==========================================  ========
``stack_not_restarted``            ``stack_not_restarted``, key ``stack:<id>``,  critical
                                   variant ``restore``, ``reason`` code
``stack_restarted``                closes it                                   -
``operation_unknown``              nothing: the alert worker owns              -
                                   ``operation_unknown`` for every type
``stack_running_on_left_node``     ``stack_running_on_left_node`` (one-shot),   high
                                   key ``stack:<id>``
``stack_running_on_two_nodes``     ``stack_running_on_two_nodes``, key         critical
                                   ``stack:<id>:node:<id>``
``stack_stopped_on_left_node``     closes it                                   -
``restore_data_failed``            ``restore_data_failed``, key ``stack:<id>``  high
                                   (variants ``stopped``,
                                   ``unhealthy``), ``targets`` list
``restore_data_complete``          closes it once its targets are restored     -
=================================  ==========================================  ========

Container names and states come from the node: the first container that is not up is kept,
bounded and filtered as for the backups. The reason is a fixed code (``other`` otherwise).
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import alerts
from ferryway_central.db.models import Stack
from ferryway_central.notify.backup_hooks import safe_code, safe_state
from ferryway_central.restores.alerting import StackRef

log = logging.getLogger(__name__)

_NAME_MAX = 128


def _first_down(containers: list[str]) -> tuple[str | None, str | None]:
    """``"<name>: <status>/<health>"`` (as the restore formats them) to a printable name and a
    Docker status word."""
    if not containers:
        return None, None
    name, _, state = containers[0].rpartition(": ")
    if not name:
        name, state = state, ""
    status = state.split("/", 1)[0]
    shown = "".join(ch for ch in name if ch.isprintable())[:_NAME_MAX] or None
    return shown, safe_state(status) if status else None


class AlertRestoreHooks:
    """``Runtime.restore_alerts`` once stage 7 is in (set by the application)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def _write(self, what: str, action: Callable[[AsyncSession], Awaitable[object]]) -> None:
        try:
            async with self._session_factory.begin() as db:
                await action(db)
        except Exception as err:  # an alert never breaks the restore
            log.error("could not record the %s alert (%s)", what, type(err).__name__)

    async def stack_not_restarted(self, ref: StackRef, containers: list[str], reason: str) -> None:
        container, state = _first_down(containers)
        code = safe_code(reason)
        operation_id = ref.operation_id  # the restore parent: the message links to the run

        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is None:
                return
            await alerts.stack_not_restarted(
                db,
                stack,
                ref.node_name,
                operation_id,
                container=container,
                container_state=state,
                reason=code,
                variant="restore",
                node_id=ref.node_id,
            )

        await self._write("stack not restarted", action)

    async def stack_restarted(self, ref: StackRef) -> None:
        stack_id = ref.stack_id
        await self._write("stack not restarted", lambda db: alerts.stack_restarted(db, stack_id))

    async def operation_unknown(self, ref: StackRef, since: datetime) -> None:
        return None  # the alert worker raises and closes it (module docstring)

    async def stack_running_on_left_node(self, ref: StackRef, *, stopped: bool = True) -> None:
        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is None or ref.node_id is None:
                return
            await alerts.stack_running_on_left_node(
                db,
                stack,
                ref.node_id,
                ref.node_name,
                ref.operation_id,
                variant=None if stopped else alerts.HELD_VARIANT,
            )

        await self._write("stack running on the node it left", action)

    async def stack_running_on_two_nodes(self, ref: StackRef) -> None:
        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is None or ref.node_id is None:
                return
            await alerts.stack_running_on_two_nodes(
                db, stack, ref.node_id, ref.node_name, ref.operation_id
            )

        await self._write("stack running on two nodes", action)

    async def stack_stopped_on_left_node(self, ref: StackRef) -> None:
        stack_id, node_id = ref.stack_id, ref.node_id
        if node_id is None:
            return
        await self._write(
            "stack running on two nodes",
            lambda db: alerts.stack_stopped_on_left_node(db, stack_id, node_id),
        )

    async def restore_data_failed(self, ref: StackRef, targets: list[str], *, state: str) -> None:
        async def action(db: AsyncSession) -> None:
            stack = await db.get(Stack, ref.stack_id)
            if stack is None:
                return
            await alerts.restore_data_failed(
                db,
                stack,
                ref.node_id,
                ref.node_name,
                ref.operation_id,
                targets,
                state=state,
            )

        await self._write("restore data failed", action)

    async def restore_data_complete(
        self, ref: StackRef, restored: list[str] | None, *, every_item: bool
    ) -> None:
        stack_id = ref.stack_id
        await self._write(
            "restore data failed",
            lambda db: alerts.restore_data_complete(db, stack_id, restored, every_item=every_item),
        )


__all__ = ["AlertRestoreHooks"]
