"""The stage 8 round alert interface (:class:`ferryway_central.schedule.alerting.ScheduleAlerts`)
on top of the stage 7 alert hooks (:mod:`ferryway_central.alerts`).

The rounds call these hooks inside their own transaction (a run's close, a missed run, a lane
start). Each hook writes in a savepoint: a failure to record an alert is logged (error type
only) and rolled back to the savepoint, so it never loses the run state written before it.

Events and severities (stage 8 design, Resolved 23):

=====================================  ===============================================  ========
Hook                                   Stage 7 event                                    Severity
=====================================  ===============================================  ========
``round_skipped``                      ``round_skipped`` (missed, held, start failed)   high
``rounds_on_time``                     closes ``round_skipped``                         -
``stacks_skipped_node_unreachable``    ``stack_skipped_node_unreachable``               high
``node_back_for_rounds``               closes ``stack_skipped_node_unreachable``        -
``backup_skipped``                     ``backup_failed``, reason ``skipped_<code>``     high
``round_summary``                      ``round_summary``                                info
=====================================  ===============================================  ========
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import alerts
from ferryway_central.db.models import Node, Stack
from ferryway_central.notify.backup_hooks import safe_code
from ferryway_central.schedule.alerting import RoundStack

log = logging.getLogger(__name__)


async def _write(db: AsyncSession, what: str, action: Callable[[], Awaitable[object]]) -> None:
    try:
        async with db.begin_nested():
            await action()
    except Exception as err:  # an alert never costs the round its state
        log.error("could not record the %s alert (%s)", what, type(err).__name__)


class AlertScheduleHooks:
    """``Runtime.schedule_alerts`` once stage 7 is in (set by the application)."""

    async def round_skipped(self, db: AsyncSession, round_name: str, planned_at: datetime) -> None:
        await _write(db, "round_skipped", lambda: alerts.round_skipped(db, round_name, planned_at))

    async def rounds_on_time(self, db: AsyncSession) -> None:
        await _write(db, "round_skipped", lambda: alerts.rounds_on_time(db))

    async def stacks_skipped_node_unreachable(
        self, db: AsyncSession, node: Node, stack_names: list[str]
    ) -> None:
        await _write(
            db,
            "stack_skipped_node_unreachable",
            lambda: alerts.stacks_skipped_node_unreachable(db, node, list(stack_names)),
        )

    async def node_back_for_rounds(self, db: AsyncSession, node_id: UUID) -> None:
        await _write(
            db, "stack_skipped_node_unreachable", lambda: alerts.node_back_for_rounds(db, node_id)
        )

    async def backup_skipped(
        self, db: AsyncSession, stack: Stack, node_name: str | None, reason: str
    ) -> None:
        await _write(
            db,
            "backup_failed",
            lambda: alerts.backup_failed(db, stack, node_name, None, reason=safe_code(reason)),
        )

    async def round_summary(
        self,
        db: AsyncSession,
        round_name: str,
        *,
        succeeded: int,
        failed: int,
        skipped: int,
        duration_s: int,
        stacks: Sequence[RoundStack],
    ) -> None:
        listed = [
            alerts.RoundStack(
                name=s.name, duration_s=s.duration_s, downtime_s=s.downtime_s, outcome=s.outcome
            )
            for s in stacks
        ]
        await _write(
            db,
            "round_summary",
            lambda: alerts.round_summary(
                db,
                round_name,
                succeeded=succeeded,
                failed=failed,
                skipped=skipped,
                duration_s=duration_s,
                stacks=listed,
            ),
        )
