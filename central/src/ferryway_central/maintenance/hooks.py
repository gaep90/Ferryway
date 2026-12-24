"""What stage 9 needs from stages built in parallel, as small interfaces with harmless defaults.
The integrator plugs the real implementations into the runtime:

- ``Runtime.maintenance_alerts`` (:class:`MaintenanceAlerts`, stage 7; wired by the
  application to :class:`ferryway_central.notify.maintenance_hooks.AlertMaintenanceHooks`).
  Every event raised here, with its severity from the specification's event table:

  ======================================  ==========  =========================================
  Hook                                    Severity    Key (stage 7)
  ======================================  ==========  =========================================
  ``integrity_check_failed``              critical    ``repository:<id>`` or
                                                      ``catalog:<destination id>``
  ``integrity_check_passed`` (resolves)   --          same key
  ``unknown_copy``                        high        ``repository:<id>:snapshot:<id>``
  ``unknown_copy_closed`` (resolves)      --          same key
  ======================================  ==========  =========================================

  ``integrity_check_failed`` carries a fixed reason code (``check_errors``,
  ``repository_missing``, ``password_mismatch``, ``check_aborted``, ``copy_missing``) and the
  number of errors; the catalog variant has no stack. Stage 7 needs these two parameters, the
  catalog variant and the close hook of ``unknown_copy`` (the stage 9 design, "Integration
  points"). No other event is raised: a failed prune or a missed window is shown on the
  repository, in Activity and on the Overview (stage 9 Resolved 19).
- ``Runtime.rounds_gate`` (:class:`RoundsGate`, stage 8 ``ScheduleService.busy()`` and
  ``wait_idle()``; wired by the application): the maintenance window waits for the rounds in
  progress.
- ``Runtime.copies_in_use`` (:class:`CopiesInUse`, stage 10 ``restores.open_copies(db,
  repository_id)``, which returns a list: wrap it in a set): copies chosen by restores that
  started and are not final are never forgotten. Not wired until stage 10's central side is in
  (the default holds no copy).

Hooks run in the caller's transaction (``db``; the caller commits). Arguments are ids, names,
codes and counts: never a password, a definition or a restic message.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TargetRef:
    """A check target: a stack's repository (``stack_id`` set), the catalog repository of a
    destination (``repository_id`` and ``stack_id`` None) or the configuration backups of a
    Portainer instance (``portainer_id`` set)."""

    target: str
    destination_id: UUID
    destination_name: str
    repository_id: UUID | None = None
    stack_id: UUID | None = None
    stack_name: str | None = None
    portainer_id: UUID | None = None
    portainer_name: str | None = None

    @property
    def is_catalog(self) -> bool:
        return self.repository_id is None and self.portainer_id is None


class MaintenanceAlerts(Protocol):
    async def integrity_check_failed(
        self,
        db: AsyncSession,
        ref: TargetRef,
        *,
        reason: str,
        num_errors: int | None,
        operation_id: UUID | None,
    ) -> None:
        """A check found errors, the repository is missing or does not open, or a copy is
        missing from it (critical, lasting)."""
        ...

    async def integrity_check_passed(self, db: AsyncSession, ref: TargetRef) -> None:
        """A check passed: resolves ``integrity_check_failed`` of the same target."""
        ...

    async def unknown_copy(self, db: AsyncSession, ref: TargetRef, snapshot_id: str) -> None:
        """A snapshot the catalog does not know (high, one per snapshot)."""
        ...

    async def unknown_copy_closed(
        self, db: AsyncSession, repository_id: UUID, snapshot_id: str
    ) -> None:
        """The unknown snapshot was acknowledged, deleted or is gone."""
        ...


class LogMaintenanceAlerts:
    """Default until stage 7 is wired: a log line per event (ids and codes only)."""

    async def integrity_check_failed(
        self,
        db: AsyncSession,
        ref: TargetRef,
        *,
        reason: str,
        num_errors: int | None,
        operation_id: UUID | None,
    ) -> None:
        log.critical("integrity check of %s failed (%s, %s errors)", ref.target, reason, num_errors)

    async def integrity_check_passed(self, db: AsyncSession, ref: TargetRef) -> None:
        log.info("integrity check of %s passed", ref.target)

    async def unknown_copy(self, db: AsyncSession, ref: TargetRef, snapshot_id: str) -> None:
        log.warning("repository %s holds unknown snapshot %s", ref.target, snapshot_id[:12])

    async def unknown_copy_closed(
        self, db: AsyncSession, repository_id: UUID, snapshot_id: str
    ) -> None:
        log.info("unknown snapshot %s of repository %s handled", snapshot_id[:12], repository_id)


class RoundsGate(Protocol):
    """Stage 8's ``ScheduleService`` is one as it is (``runtime.rounds_gate =
    runtime.schedules``). Both calls read the database in their own session: never call them
    while holding an open session (on SQLite the second write transaction would wait for the
    first one until the busy timeout)."""

    async def busy(self) -> bool:
        """True while a round runs (stage 8 ``runs_in_progress()`` above zero)."""
        ...

    async def wait_idle(self, timeout: float | None = None) -> None:
        """Return when no round runs; :class:`TimeoutError` when ``timeout`` seconds passed
        first (stage 8 ``wait_idle()``)."""
        ...


class NoRounds:
    """Default until stage 8 is wired: no round ever runs."""

    async def busy(self) -> bool:
        return False

    async def wait_idle(self, timeout: float | None = None) -> None:
        await asyncio.sleep(0)


class CopiesInUse(Protocol):
    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
        """Ids of the copies of ``repository_id`` chosen by restores that started and are
        not final (stage 10 ``restores.open_copies``)."""
        ...


class NoCopiesInUse:
    """Default until stage 10 is wired: no restore holds a copy."""

    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
        return set()


__all__ = [
    "CopiesInUse",
    "LogMaintenanceAlerts",
    "MaintenanceAlerts",
    "NoCopiesInUse",
    "NoRounds",
    "RoundsGate",
    "TargetRef",
]
