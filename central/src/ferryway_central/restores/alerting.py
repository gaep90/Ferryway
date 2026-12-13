"""Alert hooks of the restore (stage 10). Stage 7 owns :mod:`ferryway_central.alerts`; the
restore calls only this interface and the integrator plugs the real alerts in as
``Runtime.restore_alerts``. The default only logs; the application sets the stage 7 adapter
(:class:`ferryway_central.notify.restore_hooks.AlertRestoreHooks`). Arguments are ids, names and
short codes: never secrets or definition text. The hooks are awaited after the restore's own
transaction is committed, in the order the conditions happen (a "restarted" never overtakes the
"not restarted" it closes).

Events raised (severity from the specification's alert table, stage 7 design):

- ``stack_not_restarted`` (critical, lasting, key ``stack:<id>``): the in-place start is not
  healthy; the stack recreated on another node is not healthy and nothing was rolled back;
  the origin is not healthy after a rollback; the rollback is blocked (both nodes down); an
  administrator closed a mode 3 origin stop whose outcome was unknown (``stop_outcome_unknown``:
  a relocate hold may keep it down); "start anyway" is not healthy
  (``start_anyway_not_healthy``).
  Parameters: container names and their last state.
- ``stack_restarted`` (closes ``stack_not_restarted``): a later start of that stack by a
  restore, or "start anyway", is healthy.
- ``operation_unknown`` (high in stage 7): a child operation's outcome is unknown for an hour
  (stage 6 rule). Stage 7's alert worker raises and closes it for every operation type, so its
  adapter does nothing here.
- ``stack_running_on_left_node`` (high, one-shot, key ``stack:<id>``; added to stage 7 by the
  integration, design point 31): a stack left on a node by a restore was found running there
  and is being stopped again; while the central is held after a recovery (stage 11) it is left
  running and the alert says so (variant ``held``).
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StackRef:
    stack_id: UUID
    stack_name: str | None
    node_id: UUID | None
    node_name: str | None
    restore_id: UUID | None = None
    operation_id: UUID | None = None


class RestoreAlerts(Protocol):
    async def stack_not_restarted(self, ref: StackRef, containers: list[str], reason: str) -> None:
        """Critical. ``containers``: ``"<name>: <status>/<health>"`` entries."""
        ...

    async def stack_restarted(self, ref: StackRef) -> None:
        """Closes an open ``stack_not_restarted`` of the stack."""
        ...

    async def operation_unknown(self, ref: StackRef, since: datetime) -> None:
        """Warning: a child's outcome is unknown for an hour."""
        ...

    async def stack_running_on_left_node(self, ref: StackRef, *, stopped: bool = True) -> None:
        """High: a remnant of a restored stack was found running and is stopped again
        (``stopped=False``: left running, the central is held after a recovery)."""
        ...


def _name(ref: StackRef) -> str:
    return f"stack {ref.stack_name or ref.stack_id} on node {ref.node_name or ref.node_id}"


class LogRestoreAlerts:
    """Default hooks: a log line per alert (the application sets the stage 7 adapter)."""

    async def stack_not_restarted(self, ref: StackRef, containers: list[str], reason: str) -> None:
        log.critical(
            "restore %s: %s is not running (%s; %s)",
            ref.restore_id,
            _name(ref),
            reason,
            ", ".join(containers[:20]) or "no container reported",
        )

    async def stack_restarted(self, ref: StackRef) -> None:
        log.info("restore %s: %s is running again", ref.restore_id, _name(ref))

    async def operation_unknown(self, ref: StackRef, since: datetime) -> None:
        log.warning(
            "restore %s: operation %s on %s: outcome unknown since %s",
            ref.restore_id,
            ref.operation_id,
            _name(ref),
            since.isoformat(timespec="seconds"),
        )

    async def stack_running_on_left_node(self, ref: StackRef, *, stopped: bool = True) -> None:
        log.error(
            "restore %s: %s was left there by a restore and is running: %s",
            ref.restore_id,
            _name(ref),
            "stopping it" if stopped else "left running while the central is held",
        )


__all__ = ["LogRestoreAlerts", "RestoreAlerts", "StackRef"]
