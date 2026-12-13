"""Recovery hold: a central rebuilt from a catalog copy stays suspended until an administrator
confirms that the old central is off (owner decision of 11 Dec; stage 11 design, Resolved 22).

Two centrals working on the same nodes and repositories would stop the same stacks at the same
hour and forget or prune each other's copies. So the restore writes the setting
:data:`HOLD` in the same transaction that rebuilds the database (a crash right after the
restore still starts held), and while it is set:

- the rounds (stage 8): every run that comes due is recorded ``skipped`` with reason
  ``recovery_hold`` (audited, ``round_skipped`` alert, no heartbeat ping) and "run now" is
  refused; nothing is started late after the confirmation;
- the backups (stage 6): every request is refused with ``recovery_hold`` (409), "back up now"
  too; only the safety copy of a restore (run under the restore's locks) goes ahead, and a
  restic lock it finds is not removed (it may be a live one of the old central);
- the maintenance (stage 9): forget, prune and checks are refused when asked ("apply now",
  delete a copy, delete an unknown snapshot, prune, check, a maintenance pass by hand); an open
  window pass waits for the confirmation as it waits for the rounds, and a job already queued
  is deferred. A check is not read-only for the repository: it takes restic's lock and, on a
  lock it finds, runs ``unlock --remove-all``, which could remove a live lock of the old
  central or of its nodes;
- the catalog copies (stage 11): none is written (nor are old versions forgotten and pruned);
  the confirmation asks for one at once.

Restores (stage 10) are allowed: they are what a recovery is for, and every one is an explicit
administrator action.

The state is the setting ``recovery.hold`` (``{since, snapshot, catalog_created_at}`` or
absent). Settings under ``recovery.`` are not exported with the catalog, so a catalog copy never
carries the hold, and confirming it is not a configuration change. The high alert
``recovery_hold`` is open while it lasts. Every part asks :class:`RecoveryHold` through
``Runtime.recovery_hold``, inside its own transaction.
"""

from datetime import datetime
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts, settings_store
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Setting
from ferryway_central.settings_store import SettingDef

HOLD = SettingDef[dict[str, Any] | None]("recovery.hold", dict[str, Any] | None, None)
"""Set by a restore from the catalog; removed when an administrator confirms that the old
central is off."""

REASON = "recovery_hold"
"""Code of every refusal and skip caused by the hold."""

MESSAGE = (
    "this central was rebuilt from a catalog copy: rounds, backups and clean-up stay suspended "
    "until an administrator confirms that the old central is off"
)


class RecoveryHold(Protocol):
    async def held(self, db: AsyncSession) -> bool:
        """True while the central is suspended after a recovery (read in the caller's
        transaction; it must not commit)."""
        ...


class SettingHold:
    """The hold as stored in the database (the runtime's default)."""

    async def held(self, db: AsyncSession) -> bool:
        return await settings_store.get(db, HOLD) is not None


class NotHeld:
    """Never held (tests that do not exercise the hold)."""

    async def held(self, db: AsyncSession) -> bool:
        return False


def initial_value(
    *, snapshot_id: str, catalog_created_at: datetime, now: datetime | None = None
) -> dict[str, Any]:
    """The value the restore stores (only ids and times)."""
    return {
        "since": (now or utcnow()).isoformat(timespec="seconds"),
        "snapshot": snapshot_id[:16],
        "catalog_created_at": catalog_created_at.isoformat(timespec="seconds"),
    }


async def state(db: AsyncSession) -> dict[str, Any] | None:
    return await settings_store.get(db, HOLD)


async def ensure_alert(db: AsyncSession) -> bool:
    """While held, the ``recovery_hold`` alert is open (raised once: a restart does not count
    it again). Returns whether the central is held. The caller commits."""
    current = await state(db)
    if current is None:
        await alerts.recovery_hold_released(db)
        return False
    await alerts.recovery_hold(db, str(current.get("since") or ""), reraise=False)
    return True


async def release(db: AsyncSession) -> dict[str, Any] | None:
    """Remove the hold and close its alert; returns the removed value (None: was not held).
    The caller commits."""
    current = await state(db)
    if current is None:
        return None
    row = await db.get(Setting, HOLD.key)
    if row is not None:  # through the session, so a later read in it sees the change
        await db.delete(row)
        await db.flush()
    await alerts.recovery_hold_released(db)
    return current
