"""The events of the specification ("Notifiche e battito", eventi) with their severities, plus
the events later stages add (each marked where it is listed).

*Lasting* events have one open alert per ``(event, key)`` while the condition lasts, then a
"resolved" message. *One-shot* events are created closed and never deduplicated.
"""

import enum
from dataclasses import dataclass


class Severity(enum.StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"

    @property
    def rank(self) -> int:
        """Higher is more severe."""
        return _RANK[self]


_RANK = {
    Severity.INFO: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}


class Kind(enum.StrEnum):
    LASTING = "lasting"
    ONE_SHOT = "one_shot"


class EventId(enum.StrEnum):
    STACK_NOT_RESTARTED = "stack_not_restarted"
    INTEGRITY_CHECK_FAILED = "integrity_check_failed"
    RESTORE_TEST_FAILED = "restore_test_failed"
    BACKUP_FAILED = "backup_failed"
    ROUND_SKIPPED = "round_skipped"
    SECOND_COPY_FAILED = "second_copy_failed"
    STACK_SKIPPED_NODE_UNREACHABLE = "stack_skipped_node_unreachable"
    NODE_UNREACHABLE = "node_unreachable"
    OPERATION_UNKNOWN = "operation_unknown"
    UNKNOWN_COPY = "unknown_copy"
    STACK_RUNNING_ON_LEFT_NODE = "stack_running_on_left_node"
    STACK_RUNNING_ON_TWO_NODES = "stack_running_on_two_nodes"
    RESTORE_DATA_FAILED = "restore_data_failed"
    CATALOG_COPY_FAILED = "catalog_copy_failed"
    PORTAINER_BACKUP_FAILED = "portainer_backup_failed"
    PORTAINER_STACK_ELSEWHERE = "portainer_stack_elsewhere"
    RECOVERY_HOLD = "recovery_hold"
    COPY_INCOMPLETE = "copy_incomplete"
    DESTINATION_ALMOST_FULL = "destination_almost_full"
    CERTIFICATE_NOT_RENEWED = "certificate_not_renewed"
    FAILED_LOGINS = "failed_logins"
    AGENT_OUTDATED = "agent_outdated"
    MIGRATION_WAITING = "migration_waiting"
    MIGRATION_ROLLED_BACK = "migration_rolled_back"
    STACK_NEEDS_CHOICE = "stack_needs_choice"
    STACK_SCHEDULED = "stack_scheduled"
    ROUND_SUMMARY = "round_summary"


@dataclass(frozen=True)
class Event:
    id: EventId
    severity: Severity
    kind: Kind = Kind.LASTING

    @property
    def lasting(self) -> bool:
        return self.kind == Kind.LASTING


_TABLE = (
    Event(EventId.STACK_NOT_RESTARTED, Severity.CRITICAL),
    # Not in the specification's table (stage 10, design point 31): the stop of a stack found
    # running on the node it left did not succeed. Critical and lasting: "a stack never runs on
    # two nodes" may be broken, with two diverging data sets, until somebody stops it.
    Event(EventId.STACK_RUNNING_ON_TWO_NODES, Severity.CRITICAL),
    Event(EventId.INTEGRITY_CHECK_FAILED, Severity.CRITICAL),
    Event(EventId.RESTORE_TEST_FAILED, Severity.CRITICAL),
    Event(EventId.BACKUP_FAILED, Severity.HIGH),
    Event(EventId.ROUND_SKIPPED, Severity.HIGH),
    Event(EventId.SECOND_COPY_FAILED, Severity.HIGH),
    Event(EventId.STACK_SKIPPED_NODE_UNREACHABLE, Severity.HIGH),
    Event(EventId.NODE_UNREACHABLE, Severity.HIGH),
    Event(EventId.OPERATION_UNKNOWN, Severity.HIGH),
    Event(EventId.UNKNOWN_COPY, Severity.HIGH),
    # Not in the specification's table (stage 11 catalog copy): severity chosen by the
    # integration, high like a failed backup (the catalog is what a recovery starts from).
    Event(EventId.CATALOG_COPY_FAILED, Severity.HIGH),
    # Not in the specification's table (phase 2 Portainer design, Part 2, owner question 10): no
    # good copy of a Portainer instance's configuration was made. High, like a stack's backup.
    Event(EventId.PORTAINER_BACKUP_FAILED, Severity.HIGH),
    # Not in the specification's table (owner decision of 11 Dec, stage 11 Resolved 22): a
    # central rebuilt from the catalog keeps rounds and clean-up suspended until an
    # administrator confirms that the old central is off. High: nothing is backed up meanwhile.
    Event(EventId.RECOVERY_HOLD, Severity.HIGH),
    # Not in the specification's table (stage 10, design point 31): a stack a restore moved
    # away was found running on the node it left and is being stopped again. High and one-shot
    # (an instant notice); the restore stops it and does not repeat the notice for an hour.
    Event(EventId.STACK_RUNNING_ON_LEFT_NODE, Severity.HIGH, Kind.ONE_SHOT),
    # Not in the specification's table (decision of 11 Dec: an in-place restore that fails
    # partway through the write restarts the stack "with an alert"): the stack runs on
    # partly restored data. High and lasting; a later in-place or full-stack restore of the
    # stack that succeeds closes it.
    Event(EventId.RESTORE_DATA_FAILED, Severity.HIGH),
    # Not in the specification's table (phase 2, owner question 18): a migration's switch
    # failed and the stack runs on its old node again. High and one-shot.
    Event(EventId.MIGRATION_ROLLED_BACK, Severity.HIGH, Kind.ONE_SHOT),
    Event(EventId.COPY_INCOMPLETE, Severity.MEDIUM),
    Event(EventId.DESTINATION_ALMOST_FULL, Severity.MEDIUM),
    Event(EventId.CERTIFICATE_NOT_RENEWED, Severity.MEDIUM),
    Event(EventId.FAILED_LOGINS, Severity.MEDIUM),
    # Not in the specification's table (phase 2 Portainer design, 2.3): Portainer, after a restore
    # of its configuration, has a stack on the node it left. Starting it there would run it twice.
    Event(EventId.PORTAINER_STACK_ELSEWHERE, Severity.MEDIUM),
    Event(EventId.AGENT_OUTDATED, Severity.LOW),
    Event(EventId.MIGRATION_WAITING, Severity.LOW),
    # Not in the specification's table (30 Dec, schedules of a whole node): a new stack of the node
    # is Portainer or a reverse proxy and waits for a yes, or has joined the schedule.
    Event(EventId.STACK_NEEDS_CHOICE, Severity.MEDIUM, Kind.ONE_SHOT),
    Event(EventId.STACK_SCHEDULED, Severity.INFO, Kind.ONE_SHOT),
    Event(EventId.ROUND_SUMMARY, Severity.INFO, Kind.ONE_SHOT),
)

EVENTS: dict[EventId, Event] = {e.id: e for e in _TABLE}
"""Every event, in the order of the specification's table; events added by later stages sit
with their severity group."""


def get(event: EventId | str) -> Event:
    """The event with this id; ``KeyError`` for an unknown id."""
    return EVENTS[EventId(event)]
