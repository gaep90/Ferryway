"""The stage 9 maintenance alert interface
(:class:`ferryway_central.maintenance.hooks.MaintenanceAlerts`) on top of the stage 7 alert hooks
(:mod:`ferryway_central.alerts`).

Maintenance calls these hooks inside its own transaction (a check's result, a forget step's
reconcile, an acknowledge or delete by hand). Each hook writes in a savepoint: a failure to
record an alert is logged (error type only) and rolled back to the savepoint, so it never loses
the maintenance state written before it.

=====================================  ======================================  ========
Hook                                   Stage 7 event                           Severity
=====================================  ======================================  ========
``integrity_check_failed``             ``integrity_check_failed``,             critical
                                       key ``repository:<id>``, or
                                       ``catalog:<destination id>`` with the
                                       ``catalog`` variant (no stack), or
                                       ``portainer:<instance id>:<destination id>`` with the
                                       ``portainer`` variant
``integrity_check_passed``             closes it                               -
``unknown_copy``                       ``unknown_copy``,                       high
                                       key ``repository:<id>:snapshot:<id>``
``unknown_copy_closed``                closes it (resolved)                    -
=====================================  ======================================  ========

Stage 6 raises the same ``unknown_copy`` alert for snapshots its orphan scan finds. Both stages
record the snapshot in ``unknown_snapshots`` first and raise the alert only when that row is
new (:func:`ferryway_central.maintenance.unknown.record`), and both build the key from the
stored id, so one snapshot gives one alert whichever stage sees it first.
"""

import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts
from ferryway_central.db.models import Stack
from ferryway_central.maintenance.hooks import TargetRef
from ferryway_central.notify.backup_hooks import safe_code, safe_snapshot
from ferryway_central.notify.events import EventId

log = logging.getLogger(__name__)


async def _write(db: AsyncSession, what: str, action: Callable[[], Awaitable[object]]) -> None:
    try:
        async with db.begin_nested():
            await action()
    except Exception as err:  # an alert never costs the maintenance its state
        log.error("could not record the %s alert (%s)", what, type(err).__name__)


class AlertMaintenanceHooks:
    """``Runtime.maintenance_alerts`` once stage 7 is in (set by the application)."""

    async def integrity_check_failed(
        self,
        db: AsyncSession,
        ref: TargetRef,
        *,
        reason: str,
        num_errors: int | None,
        operation_id: UUID | None,
    ) -> None:
        code = safe_code(reason)

        async def action() -> None:
            if ref.is_catalog:
                await alerts.catalog_check_failed(
                    db,
                    ref.destination_id,
                    ref.destination_name,
                    operation_id,
                    reason=code,
                    num_errors=num_errors,
                )
                return
            if ref.portainer_id is not None:
                await alerts.portainer_check_failed(
                    db,
                    ref.portainer_id,
                    ref.portainer_name or "",
                    ref.destination_id,
                    ref.destination_name,
                    operation_id,
                    reason=code,
                    num_errors=num_errors,
                )
                return
            assert ref.repository_id is not None
            stack = await db.get(Stack, ref.stack_id) if ref.stack_id is not None else None
            if stack is not None:
                await alerts.integrity_check_failed(
                    db,
                    ref.repository_id,
                    stack,
                    ref.destination_name,
                    operation_id,
                    reason=code,
                    num_errors=num_errors,
                )
                return
            # The stack was removed; its repository stays and is still checked.
            await alerts.raise_alert(
                db,
                EventId.INTEGRITY_CHECK_FAILED,
                alerts.repository_key(ref.repository_id),
                {
                    "stack": ref.stack_name,
                    "destination": ref.destination_name,
                    "reason": code,
                    "num_errors": num_errors,
                    "operation_id": str(operation_id) if operation_id else None,
                },
                operation_id=operation_id,
            )

        await _write(db, "integrity_check_failed", action)

    async def integrity_check_passed(self, db: AsyncSession, ref: TargetRef) -> None:
        async def action() -> None:
            if ref.is_catalog:
                await alerts.catalog_check_passed(db, ref.destination_id)
            elif ref.portainer_id is not None:
                await alerts.portainer_check_passed(db, ref.portainer_id, ref.destination_id)
            elif ref.repository_id is not None:
                await alerts.integrity_check_passed(db, ref.repository_id)

        await _write(db, "integrity_check_failed", action)

    async def unknown_copy(self, db: AsyncSession, ref: TargetRef, snapshot_id: str) -> None:
        async def action() -> None:
            if ref.repository_id is None or ref.stack_id is None:
                return
            stack = await db.get(Stack, ref.stack_id)
            if stack is None:
                return
            await alerts.unknown_copy(
                db, ref.repository_id, stack, ref.destination_name, safe_snapshot(snapshot_id)
            )

        await _write(db, "unknown_copy", action)

    async def unknown_copy_closed(
        self, db: AsyncSession, repository_id: UUID, snapshot_id: str
    ) -> None:
        await _write(
            db,
            "unknown_copy",
            lambda: alerts.unknown_copy_closed(db, repository_id, safe_snapshot(snapshot_id)),
        )
