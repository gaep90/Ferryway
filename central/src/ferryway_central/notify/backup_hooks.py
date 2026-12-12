"""The stage 6 backup alert interface (:class:`ferryway_central.backup.alerting.BackupAlerts`)
on top of the stage 7 alert store.

The backup calls these hooks after its own transaction is committed; each hook opens a short
write transaction of its own, so an alert never holds the backup's rows. A failure to record an
alert is logged (error type only) and never changes the backup.

Values that come from the node or the repository (container names and states, snapshot ids)
are bounded and filtered here: a node can write them, so they are not trusted as text. The
operation tag of an unknown snapshot is never stored.

``operation_unknown`` is owned by the alert worker (:meth:`Notifier.check_unknown_operations`,
every minute: it also closes the alert when the operation leaves ``unknown``), so the hook does
nothing here.
"""

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import alerts
from ferryway_central.backup.alerting import OperationRef
from ferryway_central.db.models import Stack
from ferryway_central.db.models_destinations import Destination, Repository

log = logging.getLogger(__name__)

_CODE = re.compile(r"[a-z0-9_]{1,64}")
_STATE = re.compile(r"[a-z]{1,16}")
_SNAPSHOT = re.compile(r"[0-9a-f]{64}")
_NAME_MAX = 128


def safe_code(value: str) -> str:
    """A fixed failure code, or ``other`` for anything that does not look like one."""
    return value if _CODE.fullmatch(value) else "other"


def safe_state(value: str) -> str | None:
    """A Docker status or health word (``exited``, ``unhealthy``...), or nothing."""
    return value if _STATE.fullmatch(value) else None


def safe_snapshot(value: str) -> str:
    """The snapshot id when it is a restic id; otherwise a stable stand-in derived from it, so
    one odd snapshot still gets one alert and its raw text is never shown."""
    if _SNAPSHOT.fullmatch(value):
        return value
    return "invalid-" + hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:16]


def _printable(value: str) -> str:
    return "".join(ch for ch in value if ch.isprintable())[:_NAME_MAX]


class AlertBackupHooks:
    """``Runtime.backup_alerts`` once stage 7 is in (set by the application)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def _write(self, what: str, action: Callable[[AsyncSession], Awaitable[object]]) -> None:
        try:
            async with self._session_factory.begin() as db:
                await action(db)
        except Exception as err:  # an alert never breaks the backup
            log.error("could not record the %s alert (%s)", what, type(err).__name__)

    @staticmethod
    async def _stack(db: AsyncSession, op: OperationRef) -> Stack | None:
        return await db.get(Stack, op.stack_id) if op.stack_id is not None else None

    async def operation_unknown(self, op: OperationRef, since: datetime) -> None:
        return None  # the alert worker raises and closes it (module docstring)

    async def backup_failed(self, op: OperationRef, reason: str, stack_touched: bool) -> None:
        async def action(db: AsyncSession) -> None:
            stack = await self._stack(db, op)
            if stack is not None:
                await alerts.backup_failed(
                    db, stack, op.node_name, op.operation_id, safe_code(reason)
                )

        await self._write("backup failed", action)

    async def copy_incomplete(self, op: OperationRef, unreadable_count: int) -> None:
        async def action(db: AsyncSession) -> None:
            stack = await self._stack(db, op)
            if stack is not None:
                await alerts.copy_incomplete(db, stack, op.node_name, op.operation_id)

        await self._write("copy incomplete", action)

    async def stack_not_restarted(
        self, op: OperationRef, containers: list[tuple[str, str]]
    ) -> None:
        name, state = containers[0] if containers else (None, None)

        async def action(db: AsyncSession) -> None:
            stack = await self._stack(db, op)
            if stack is not None:
                await alerts.stack_not_restarted(
                    db,
                    stack,
                    op.node_name,
                    op.operation_id,
                    container=_printable(name) if name else None,
                    container_state=safe_state(state) if state else None,
                )

        await self._write("stack not restarted", action)

    async def unknown_copy(self, repository_id: UUID, snapshot_id: str, operation_tag: str) -> None:
        async def action(db: AsyncSession) -> None:
            repo = await db.get(Repository, repository_id)
            if repo is None:
                return
            stack = await db.get(Stack, repo.stack_id)
            destination = await db.get(Destination, repo.destination_id)
            if stack is None:
                return
            await alerts.unknown_copy(
                db,
                repository_id,
                stack,
                destination.name if destination is not None else "",
                safe_snapshot(snapshot_id),
            )

        await self._write("unknown copy", action)

    async def backup_succeeded(self, op: OperationRef) -> None:
        if op.stack_id is not None:
            stack_id = op.stack_id
            await self._write("backup failed", lambda db: alerts.backup_succeeded(db, stack_id))

    async def stack_restarted(self, op: OperationRef) -> None:
        if op.stack_id is not None:
            stack_id = op.stack_id
            await self._write(
                "stack not restarted", lambda db: alerts.stack_restarted(db, stack_id)
            )

    async def copy_complete(self, op: OperationRef) -> None:
        if op.stack_id is not None:
            stack_id = op.stack_id
            await self._write("copy incomplete", lambda db: alerts.copy_complete(db, stack_id))


__all__ = ["AlertBackupHooks", "safe_code", "safe_snapshot", "safe_state"]
