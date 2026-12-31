"""The "maintenance" card of the Overview (stage 12 ``GET /overview``, field ``maintenance``)."""

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.models_destinations import Destination, Repository, RepositoryStatus
from ferryway_central.db.models_maintenance import (
    CheckOutcome,
    PruneOutcome,
    RepositoryCheckState,
    UnknownSnapshot,
)

NOT_CHECKED_AFTER = timedelta(days=14)


async def overview_counts(db: AsyncSession, now: datetime | None = None) -> dict[str, int]:
    """``{to_verify, not_checked_14d, prune_failed, unknown_copies}``:

    - repositories to verify (``check_failed``) and catalog repositories whose last check found
      errors;
    - repositories in use (initialised, destination enabled) not checked for 14 days (never
      checked: since they were created);
    - repositories whose last prune failed;
    - unknown snapshots not acknowledged, removed or gone."""
    now = now or utcnow()
    states = {s.target: s for s in await db.scalars(select(RepositoryCheckState))}
    repos = list(
        await db.execute(
            select(Repository.id, Repository.status, Repository.created_at)
            .join(Destination, Destination.id == Repository.destination_id)
            .where(Destination.enabled.is_(True), Repository.restic_id.is_not(None))
        )
    )
    to_verify = sum(1 for _, status, _at in repos if status == RepositoryStatus.CHECK_FAILED.value)
    to_verify += sum(
        1
        for target, s in states.items()
        if target.startswith("catalog:") and s.last_check_outcome == CheckOutcome.ERRORS.value
    )
    not_checked = 0
    for repository_id, _status, created_at in repos:
        state = states.get(f"repository:{repository_id}")
        last = (state.last_check_at if state else None) or created_at
        if now - last > NOT_CHECKED_AFTER:
            not_checked += 1
    prune_failed = sum(
        1 for s in states.values() if s.last_prune_outcome == PruneOutcome.FAILED.value
    )
    unknown = await db.scalar(
        select(func.count())
        .select_from(UnknownSnapshot)
        .where(
            UnknownSnapshot.acknowledged_at.is_(None),
            UnknownSnapshot.removed_at.is_(None),
            UnknownSnapshot.gone_at.is_(None),
        )
    )
    return {
        "to_verify": to_verify,
        "not_checked_14d": not_checked,
        "prune_failed": prune_failed,
        "unknown_copies": int(unknown or 0),
    }
