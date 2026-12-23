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
  (``start_anyway_not_healthy``), or was never run by a node busy or away until the limit
  (``start_anyway_not_run``).
  Parameters: container names and their last state.
- ``stack_restarted`` (closes ``stack_not_restarted``): a later start of that stack by a
  restore, or "start anyway", is healthy.
- ``operation_unknown`` (high in stage 7): a child operation's outcome is unknown for an hour
  (stage 6 rule). Stage 7's alert worker raises and closes it for every operation type, so its
  adapter does nothing here.
- ``stack_running_on_left_node`` (high, one-shot, key ``stack:<id>``; added to stage 7 by the
  integration, design point 31): a stack left stopped on a node by a restore was found running
  and is being stopped again; while the central is held after a recovery (stage 11) it is left
  running and the alert says so (variant ``held``).
- ``stack_running_on_two_nodes`` (critical, lasting, one per stack and node left; design point
  31): that stop did not succeed (it failed, was refused or never delivered, or its outcome is
  unknown for an hour), so the stack may be running on two nodes. The alert worker opens it too,
  from the open claim and its last stop, should this call be lost.
- ``stack_stopped_on_left_node`` (closes ``stack_running_on_two_nodes``): a later stop on that
  node succeeded. The alert worker closes it too, from the inventories.
- ``restore_data_failed`` (high, lasting, key ``stack:<id>``; decision of 11 Dec): an in-place
  restore failed partway through a write the agent had begun (also when a cancel or a central
  restart ended it), and the stack was started again on partly restored data (``state``
  ``running``), started again but not healthy (``unhealthy``), or it was not running before
  the restore and stays stopped on it (``stopped``). ``targets`` are the volumes and bind
  paths the run may have left partly written; a
  second failed run adds its own. ``restore_data_complete`` closes it when a later restore of
  the stack succeeded: a full-stack restore (``restored`` is None: the stack runs on volumes
  it created), or an in-place restore that wrote every recorded target again
  (``every_item``: it wrote every item of its copy, used when the targets were too many to
  record).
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

    async def stack_running_on_two_nodes(self, ref: StackRef) -> None:
        """Critical: the stop of a remnant found running on ``ref.node_id`` did not succeed."""
        ...

    async def stack_stopped_on_left_node(self, ref: StackRef) -> None:
        """Closes an open ``stack_running_on_two_nodes`` of the stack on ``ref.node_id``."""
        ...

    async def restore_data_failed(self, ref: StackRef, targets: list[str], *, state: str) -> None:
        """High: an in-place write failed partway; ``state`` (``running``, ``unhealthy``,
        ``stopped``): what became of the stack on that data."""
        ...

    async def restore_data_complete(
        self, ref: StackRef, restored: list[str] | None, *, every_item: bool
    ) -> None:
        """Closes an open ``restore_data_failed`` of the stack when ``restored`` covers its
        targets (module docstring)."""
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

    async def stack_running_on_two_nodes(self, ref: StackRef) -> None:
        log.critical(
            "restore %s: %s was left there by a restore and could not be stopped: it may be "
            "running on two nodes",
            ref.restore_id,
            _name(ref),
        )

    async def stack_stopped_on_left_node(self, ref: StackRef) -> None:
        log.info("restore %s: %s is stopped again", ref.restore_id, _name(ref))

    async def restore_data_failed(self, ref: StackRef, targets: list[str], *, state: str) -> None:
        log.error(
            "restore %s: the write failed partway; %s is %s on partly restored data",
            ref.restore_id,
            _name(ref),
            state,
        )

    async def restore_data_complete(
        self, ref: StackRef, restored: list[str] | None, *, every_item: bool
    ) -> None:
        log.info("restore %s: %s was restored", ref.restore_id, _name(ref))


__all__ = ["LogRestoreAlerts", "RestoreAlerts", "StackRef"]
