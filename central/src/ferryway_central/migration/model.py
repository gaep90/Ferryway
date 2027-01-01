"""Constants of the migration (docs/dev/phase2-design.md): stretch and child types, steps,
timeouts, failure reasons and error codes."""

from datetime import timedelta

from ferryway_central.restores import model as rm

# --- the four stretches: parent operations run by the central (never sent to an agent) ---
TYPE_PRECOPY = "migration.precopy"
TYPE_SWITCH = "migration.switch"
TYPE_RETURN = "migration.return"
TYPE_CLEANUP = "migration.cleanup"
PARENT_TYPES = frozenset({TYPE_PRECOPY, TYPE_SWITCH, TYPE_RETURN, TYPE_CLEANUP})

# --- the seven phase 2 agent types (P2) ---
TYPE_SOURCE_CHECK = "migration.source.check"
TYPE_CHECK = "migration.check"
TYPE_COPY = "migration.copy"
TYPE_IMAGE_EXPORT = "image.export"
TYPE_IMAGE_IMPORT = "image.import"
TYPE_ADDRESS_PROBE = "network.address_probe"
TYPE_STACK_REMOVE = "stack.remove"
AGENT_TYPES = frozenset(
    {
        TYPE_SOURCE_CHECK,
        TYPE_CHECK,
        TYPE_COPY,
        TYPE_IMAGE_EXPORT,
        TYPE_IMAGE_IMPORT,
        TYPE_ADDRESS_PROBE,
        TYPE_STACK_REMOVE,
    }
)
"""A node whose agent does not announce all of these is "agent too old" (P3)."""

CHILD_TYPES = AGENT_TYPES | frozenset(
    {
        rm.TYPE_VOLUME_CREATE,
        rm.TYPE_NETWORK_CREATE,
        rm.TYPE_DATA,
        rm.TYPE_IMAGES_CHECK,
        rm.TYPE_STACK_CHECK,
        rm.TYPE_STACK_RECREATE,
        rm.TYPE_STACK_STOP,
        rm.TYPE_STACK_START,
    }
)
"""Agent operations a migration sends (with ``migration_id``); stage 6 backups of a stretch
are the backup service's."""

READING_TYPES = frozenset(
    {
        TYPE_IMAGE_IMPORT,
        rm.TYPE_DATA,
        rm.TYPE_IMAGES_CHECK,
        rm.TYPE_STACK_CHECK,
        rm.TYPE_STACK_RECREATE,
    }
)
WRITING_TYPES = frozenset({TYPE_COPY, TYPE_IMAGE_EXPORT})

TIMEOUTS: dict[str, timedelta] = {
    **rm.TIMEOUTS,
    TYPE_SOURCE_CHECK: timedelta(minutes=30),
    TYPE_CHECK: timedelta(minutes=10),
    TYPE_COPY: timedelta(hours=24),
    TYPE_IMAGE_EXPORT: timedelta(minutes=60),
    TYPE_IMAGE_IMPORT: timedelta(minutes=60),
    TYPE_ADDRESS_PROBE: timedelta(minutes=2),
    # The agent's own bound for a removal once it began (``maxRemove``): it is not cut half-way.
    TYPE_STACK_REMOVE: timedelta(minutes=30),
}

STEPS: dict[str, tuple[str, ...]] = {
    TYPE_PRECOPY: ("recheck", "prepare", "source", "data", "images", "close"),
    TYPE_SWITCH: (
        "recheck",
        "definition",
        "updates",
        "stop",
        "final_copy",
        "data",
        "address_probe",
        "recreate",
        "health",
        "switch",
        "close",
        "rollback",
    ),
    TYPE_RETURN: (
        "recheck",
        "stop_new",
        "copy",
        "data",
        "switch_back",
        "start_old",
        "close",
        "rollback",
    ),
    TYPE_CLEANUP: ("recheck", "portainer", "remove", "close"),
}

CANCELLABLE_SWITCH_STEPS = frozenset(
    {"recheck", "definition", "updates", "stop", "final_copy", "data", "address_probe"}
)
"""P12: cancel during the switch rolls back up to the address probe (and while C4 waits for
Portainer)."""

# --- times ---
CHECKS_VALID = timedelta(minutes=30)
CHECKS_EXPIRE = timedelta(hours=24)
"""Checks not followed by a pre-copy are cancelled (``expired``)."""
IDLE_EXPIRE = timedelta(days=30)
"""``ready``, ``precopied``, ``rolled_back`` without an action are cancelled (``expired``)."""
REMINDER_AFTER = timedelta(days=7)
PRECOPY_FRESH = timedelta(hours=24)
"""A data copy younger than this is used as the pre-copy source (non-database stacks)."""
FINAL_META_WAIT = timedelta(minutes=10)
PORTAINER_RETRY = timedelta(minutes=2)
PORTAINER_SWITCH_WAIT = timedelta(minutes=30)
PORTAINER_CLEANUP_WAIT = timedelta(hours=24)
QUEUE_DEADLINE = timedelta(hours=12)
CLEANUP_QUEUE = timedelta(days=3650)
"""The cleanup waits for the old node as long as it takes (state ``cleaning``)."""
ORIGIN_LOST = timedelta(days=1)
""""Close without cleaning up": the old node unreachable for more than this."""
ARRIVAL_LOST = timedelta(days=1)
"""The new node counts as lost after this (owner question 55, as the old one)."""
CENTRAL_UP = timedelta(minutes=15)
"""How long the central must have been running before a node away counts as lost: after the
central's own stop every node was last seen long ago."""
PATIENT_START = timedelta(hours=12)
"""How long the start that ends a rollback, or a return's way back, waits for its node."""
INVENTORY_FRESH = timedelta(minutes=3)
ORIGIN_SILENT = timedelta(minutes=3)
"""How long the switch waits for the old node to say that its stack is still stopped, right
before the new one is created (owner question 56)."""
REQUEST_INVENTORY = timedelta(seconds=45)
"""Longest wait of a request (confirm, "start on the old node anyway") for a node's inventory,
as stage 10's "start anyway"."""
CONFIRM_HEALTH = timedelta(seconds=20)
"""How long the new node waits for its containers in the check of a confirmation (they must
stay up for 10 s)."""
DELIVERY = rm.DELIVERY
GRANT_MARGIN = rm.GRANT_MARGIN
SPACE_MARGIN_RATIO = 0.10
SPACE_MARGIN_MIN = 1 << 30

MIGRATION_LABEL = "io.ferryway.migration"

FAILURE_REASONS = frozenset(
    {
        "central_restarted",
        "recovery_hold",
        "checks_failed",
        "checks_stale",
        "definition_changed",
        "origin_stop_failed",
        "updates_not_suspended",
        "final_copy_failed",
        "final_copy_meta",
        "downtime_limit",
        "cancelled",
        "data_failed",
        "address_in_use",
        "address_probe_failed",
        "recreate_failed",
        "portainer_no_image",
        "portainer_unavailable",
        "portainer_ambiguous",
        "portainer_stack_changed",
        "not_healthy",
        "rollback_blocked",
        "origin_not_healthy",
        "precopy_failed",
        "arrival_changed",
        "image_failed",
        "node_revoked",
        "stack_deleted",
        "remnant_running",
        "queue_expired",
        "expired",
        "final_copy_incomplete",
        "origin_stop_unknown",
        "items_changed",
        "old_stack_running",
        "origin_unreachable",
        "origin_gone",
        "origin_key_taken",
        "arrival_unreachable",
        "arrival_back",
        "return_stop_failed",
        "return_stop_unknown",
        "return_copy_failed",
        "return_data_failed",
        "origin_start_failed",
        "remove_failed",
    }
)

CAN_FLAGS = (
    "cancel",
    "precopy",
    "switch",
    "confirm",
    "return",
    "return_lost",
    "start_new",
    "start_origin",
    "start_origin_lost",
    "arrival_stop",
    "remove_prepared",
    "close",
    "retry",
    "retry_cleanup",
    "portainer_retry",
    "check",
    "edit_choices",
)
