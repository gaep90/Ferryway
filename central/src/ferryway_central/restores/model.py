"""Constants of the restore: operation types, parent steps, child timeouts and codes."""

from datetime import timedelta

TYPE_RESTORE = "restore"
TYPE_VOLUME_CREATE = "restore.volume.create"
TYPE_NETWORK_CREATE = "restore.network.create"
TYPE_DATA = "restore.data"
TYPE_DATA_CHECK = "restore.data.check"
TYPE_IMAGES_CHECK = "restore.images.check"
TYPE_STACK_RECREATE = "restore.stack.recreate"
TYPE_STACK_CHECK = "restore.stack.check"
TYPE_STACK_STOP = "stack.stop"
TYPE_STACK_START = "stack.start"
TYPE_TEST = "restore.test"
"""Phase 3: owned by :class:`~ferryway_central.restoretest.service.RestoreTestService`."""
TYPE_AGENT_UPDATE = "agent.update"
"""Phase 3: owned by :class:`~ferryway_central.agentupdate.service.AgentUpdateService`."""

CHILD_TYPES = frozenset(
    {
        TYPE_VOLUME_CREATE,
        TYPE_NETWORK_CREATE,
        TYPE_DATA,
        TYPE_DATA_CHECK,
        TYPE_IMAGES_CHECK,
        TYPE_STACK_RECREATE,
        TYPE_STACK_CHECK,
        TYPE_STACK_STOP,
        TYPE_STACK_START,
    }
)
"""Agent operations owned by the restore service (the safety copy is a stage 6 ``backup``)."""

READING_TYPES = frozenset(
    {TYPE_DATA, TYPE_DATA_CHECK, TYPE_IMAGES_CHECK, TYPE_STACK_RECREATE, TYPE_STACK_CHECK}
)
"""Child types that read the repository: a stage 5 ``read`` grant each (design point 4)."""


TIMEOUTS: dict[str, timedelta] = {
    TYPE_VOLUME_CREATE: timedelta(minutes=2),
    TYPE_NETWORK_CREATE: timedelta(minutes=2),
    TYPE_DATA: timedelta(hours=24),
    TYPE_DATA_CHECK: timedelta(minutes=10),
    TYPE_TEST: timedelta(hours=24),
    TYPE_AGENT_UPDATE: timedelta(minutes=45),  # 30 for the download, then the replacement
    TYPE_IMAGES_CHECK: timedelta(minutes=30),
    TYPE_STACK_CHECK: timedelta(minutes=30),
    TYPE_STACK_RECREATE: timedelta(minutes=60),
    TYPE_STACK_STOP: timedelta(minutes=10),
    TYPE_STACK_START: timedelta(minutes=5),  # plus the health timeout
}

DELIVERY = timedelta(minutes=5)
"""Delivery deadline of every child (stage 6)."""
GRANT_MARGIN = timedelta(minutes=10)
BUSY_RETRY = timedelta(seconds=30)
ADMISSION_GRACE = timedelta(seconds=180)
SILENCE = timedelta(seconds=90)
UNKNOWN_ALERT_AFTER = timedelta(hours=1)
PREFLIGHT_VALID = timedelta(minutes=30)
BUSY_LIMIT = PREFLIGHT_VALID
"""A child without a parent that the agent refused as ``BUSY`` for this long fails
(``node_busy``) and gives the node back, like one that never got the node's lock."""
DRAFT_LIFETIME = timedelta(hours=24)
QUEUE_DEADLINE = timedelta(hours=12)
PORTAINER_RETRY = timedelta(minutes=2)
PORTAINER_WAIT = timedelta(hours=24)
PORTAINER_DEPLOY_WAIT = timedelta(minutes=5)
"""Shortest wait of the Portainer route for a created stack to leave Portainer's "deploying"
state (Portainer 2.45 deploys after answering the create); the stack's health timeout when
longer. A deployment still running, or a status that cannot be read, at the end of the wait
is an unknown outcome: the run is blocked, never rolled back onto the origin."""


def portainer_deploy_wait(health_timeout_s: int) -> timedelta:
    """How long a created Portainer stack may stay "deploying" (see above)."""
    return max(PORTAINER_DEPLOY_WAIT, timedelta(seconds=health_timeout_s))


HOLD_IDLE = timedelta(minutes=60)
INVENTORY_FRESH = timedelta(minutes=3)
START_ANYWAY_INVENTORY = timedelta(seconds=45)
"""Longest wait of "Start on the original node anyway" for the arrival node's inventory."""
REMNANT_RETRY = timedelta(hours=1)
"""A remnant whose last stop failed is not stopped (nor alerted) again before this."""
OUTCOME_LOST = "outcome_lost"
"""Failure of a remnant's stop whose outcome no longer exists: unknown for ``REMNANT_RETRY`` and
absent from the journal the node sent since."""
MAX_LOG_LINES = 10_000
MAX_LOG_TEXT = 1024

# Parent steps (operation_step rows), per mode.
STEPS = {
    "in_place": ("recheck", "safety_copy", "volumes", "stop", "data", "start", "close"),
    "new_volumes": ("recheck", "volumes", "data", "close"),
    "full_stack": (
        "recheck",
        "volumes",
        "images",
        "stop",
        "data",
        "recreate",
        "switch",
        "rollback",
        "close",
    ),
}

DATA_CHECK_CODES = frozenset(
    {
        "volume_missing",
        "volume_not_local",
        "in_use",
        "used_outside_stack",
        "target_not_empty",
        "source_missing",
        "system_path",
        "unsupported_path",
        "target_outside_stack",
        "stack_unknown",
        "own_container",
        "repository",
    }
)
"""restore.data failures reached before anything is written (``data_refused``)."""

RECREATE_NOTHING_CODES = frozenset(
    {
        "stack_exists",
        "image_unavailable",
        "files_differ",
        "unsafe_setting",
        "definition_missing",
        "definition_invalid",
        "network_missing",
        "volume_missing",
        "repository",
        "own_container",
        "unsupported_path",
    }
)
"""restore.stack.recreate failures that created no container (design, mode 3 table)."""
