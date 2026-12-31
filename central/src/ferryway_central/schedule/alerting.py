"""Alert and heartbeat-ping hooks of the backup rounds (stage 8).

The rounds call only these interfaces. The application plugs in the stage 7 alerts as
``Runtime.schedule_alerts`` (:class:`ferryway_central.notify.schedule_hooks.AlertScheduleHooks`)
and the stage 7 ping sender (:func:`ferryway_central.notify.ping.round_ping`) as
``Runtime.round_ping``. The alert hooks have the shapes of the stage 7 functions in
``ferryway_central.alerts`` (async, inside the caller's transaction). Events and severities
(specification, "Notifiche e battito"):

=================================  ==========================================  ========
Hook                               Stage 7 event (specification row)           Severity
=================================  ==========================================  ========
``round_skipped``                  ``round_skipped`` (run skipped)              high
``rounds_on_time``                 closes ``round_skipped``                    -
``stacks_skipped_node_unreachable``  ``stack_skipped_node_unreachable``         high
``node_back_for_rounds``           closes ``stack_skipped_node_unreachable``   -
``backup_skipped``                 ``backup_failed`` with ``skipped_<code>``   high
``round_summary``                  ``round_summary`` (end of run summary)       info
=================================  ==========================================  ========

The defaults (tests, a runtime built without the application) only log and never call a
URL. Arguments are names, ids and fixed codes: never a ping URL.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Node, Stack
from ferryway_central.notify.ping import PingResult

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class RoundStack:
    """One stack of a finished run for the summary. ``outcome``: ``succeeded``, ``incomplete``,
    ``failed``, ``skipped``, ``cancelled`` or ``unknown`` (a key of stage 7's
    ``alerts.ROUND_OUTCOMES``; the adapter maps it to ``alerts.RoundStack`` by name)."""

    name: str
    outcome: str
    duration_s: int
    downtime_s: int


class ScheduleAlerts(Protocol):
    async def round_skipped(self, db: AsyncSession, round_name: str, planned_at: datetime) -> None:
        """A run whose time came while the central was off or stalled, or while the rounds
        were held after a recovery (high)."""
        ...

    async def rounds_on_time(self, db: AsyncSession) -> None:
        """A round started on time: closes the open ``round_skipped`` alert."""
        ...

    async def stacks_skipped_node_unreachable(
        self, db: AsyncSession, node: Node, stack_names: list[str]
    ) -> None:
        """Stacks of a run skipped because their node was not reachable (high)."""
        ...

    async def node_back_for_rounds(self, db: AsyncSession, node_id: UUID) -> None:
        """The node was reachable at a run: closes its ``stack_skipped_node_unreachable``."""
        ...

    async def backup_skipped(
        self, db: AsyncSession, stack: Stack, node_name: str | None, reason: str
    ) -> None:
        """A round's backup of ``stack`` did not happen; ``reason`` is ``skipped_<code>``.
        Stage 7: ``alerts.backup_failed(db, stack, node_name, None, reason=reason)`` (high)."""
        ...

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
        """End of run summary (one-shot, info)."""
        ...


class LogScheduleAlerts:
    """Default hooks of a runtime built without the application: a log line per alert."""

    async def round_skipped(self, db: AsyncSession, round_name: str, planned_at: datetime) -> None:
        log.warning(
            "round %r skipped: its time %s came while the central was not running",
            round_name,
            planned_at.isoformat(timespec="minutes"),
        )

    async def rounds_on_time(self, db: AsyncSession) -> None:
        return None

    async def stacks_skipped_node_unreachable(
        self, db: AsyncSession, node: Node, stack_names: list[str]
    ) -> None:
        log.warning(
            "node %s not reachable: %d stack(s) of the round skipped", node.name, len(stack_names)
        )

    async def node_back_for_rounds(self, db: AsyncSession, node_id: UUID) -> None:
        return None

    async def backup_skipped(
        self, db: AsyncSession, stack: Stack, node_name: str | None, reason: str
    ) -> None:
        log.error("round backup of stack %s on node %s: %s", stack.name, node_name, reason)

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
        log.info(
            "round %r finished in %d s: %d succeeded, %d failed, %d skipped",
            round_name,
            duration_s,
            succeeded,
            failed,
            skipped,
        )


PingOutcome = PingResult
"""Result of a heartbeat ping (stage 7 :class:`~ferryway_central.notify.ping.PingResult`).
``error`` is a fixed code (``timeout``, ``unreachable``, ``tls``, ``redirect``,
``http_<status>``...)."""


class RoundPinger(Protocol):
    async def __call__(
        self, success_url: str | None, failure_url: str | None, *, succeeded: bool
    ) -> PingOutcome:
        """Stage 7 ``notify.ping.round_ping``: the success URL when ``succeeded``, otherwise
        the failure URL when set. Never logs or returns the URL."""
        ...


async def unwired_ping(
    success_url: str | None, failure_url: str | None, *, succeeded: bool
) -> PingOutcome:
    """Default sender of a runtime built without the application: nothing is called and the
    run records the failure code ``unavailable`` (never ``sent``)."""
    if not (success_url if succeeded else failure_url):
        return PingOutcome(called=False, ok=True)
    log.warning("heartbeat ping not sent: no ping sender is configured")
    return PingOutcome(called=True, ok=False, attempts=0, error="unavailable")


__all__ = [
    "LogScheduleAlerts",
    "PingOutcome",
    "RoundPinger",
    "RoundStack",
    "ScheduleAlerts",
    "unwired_ping",
]
