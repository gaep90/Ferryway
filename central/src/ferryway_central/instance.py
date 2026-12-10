"""Single running instance lease.

One row (``id = 1``) in ``instance_lease`` names the running central. A new instance takes it
only if the row is missing or its heartbeat is older than :data:`STALE_AFTER`; otherwise it
must exit. The holder refreshes the heartbeat every :data:`HEARTBEAT_EVERY` and deletes the
row on clean shutdown. Conditional ``UPDATE``/``INSERT`` only: works the same on SQLite and
PostgreSQL, no advisory locks.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import CursorResult, delete, inspect, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.clock import utcnow
from ferryway_central.db.models import InstanceLease
from ferryway_central.ids import uuid7

log = logging.getLogger(__name__)

STALE_AFTER = timedelta(seconds=30)
HEARTBEAT_EVERY = timedelta(seconds=10)
LEASE_ID = 1


class InstanceAlreadyRunningError(RuntimeError):
    """Another central holds a fresh lease on the same database."""


class Lease:
    """The lease of this process. ``holder`` is a fresh random id per process."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        holder: UUID | None = None,
        clock: Callable[[], datetime] = utcnow,
        stale_after: timedelta = STALE_AFTER,
    ) -> None:
        self._sessions = session_factory
        self.holder = holder or uuid7()
        self._clock = clock
        self._stale_after = stale_after

    async def acquire(self) -> None:
        """Take the lease or raise :class:`InstanceAlreadyRunningError`."""
        now = self._clock()
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(InstanceLease)
                .where(
                    InstanceLease.id == LEASE_ID,
                    or_(
                        InstanceLease.holder == self.holder,
                        InstanceLease.heartbeat_at < now - self._stale_after,
                    ),
                )
                .values(holder=self.holder, heartbeat_at=now)
            )
            if _rowcount(result) == 1:
                return
        try:
            async with self._sessions.begin() as session:
                session.add(InstanceLease(id=LEASE_ID, holder=self.holder, heartbeat_at=now))
        except IntegrityError:
            raise self._running_error() from None

    async def ensure_free(self) -> None:
        """Raise :class:`InstanceAlreadyRunningError` if another instance holds a fresh lease.

        Read only, and safe before migrations: nothing happens while the table does not exist
        yet. Called before migrating so a second central never changes the schema under a
        running one."""
        now = self._clock()
        async with self._sessions() as session:
            conn = await session.connection()
            exists = await conn.run_sync(
                lambda c: inspect(c).has_table(InstanceLease.__tablename__)
            )
            if not exists:
                return
            row = await session.get(InstanceLease, LEASE_ID)
        if (
            row is not None
            and row.holder != self.holder
            and row.heartbeat_at >= now - self._stale_after
        ):
            raise self._running_error()

    def _running_error(self) -> InstanceAlreadyRunningError:
        return InstanceAlreadyRunningError(
            "another Ferryway central is running on this database; stop it first "
            f"(a stopped instance releases its lease within {self._stale_after.seconds} s)"
        )

    async def heartbeat(self) -> bool:
        """Refresh the heartbeat. False means the lease was lost to another instance."""
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(InstanceLease)
                .where(InstanceLease.id == LEASE_ID, InstanceLease.holder == self.holder)
                .values(heartbeat_at=self._clock())
            )
            return _rowcount(result) == 1

    async def release(self) -> None:
        """Drop the lease if this process holds it."""
        async with self._sessions.begin() as session:
            await session.execute(
                delete(InstanceLease).where(
                    InstanceLease.id == LEASE_ID, InstanceLease.holder == self.holder
                )
            )

    async def keep_alive(
        self, on_lost: Callable[[], None], every: timedelta = HEARTBEAT_EVERY
    ) -> None:
        """Heartbeat loop (run as a task). Calls ``on_lost`` once and stops if the lease is lost.

        Database errors are logged and retried at the next tick.
        """
        while True:
            await asyncio.sleep(every.total_seconds())
            try:
                held = await self.heartbeat()
            except Exception:
                log.exception("instance lease heartbeat failed")
                continue
            if not held:
                log.critical("instance lease lost: another central took over this database")
                on_lost()
                return


def _rowcount(result: object) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)
