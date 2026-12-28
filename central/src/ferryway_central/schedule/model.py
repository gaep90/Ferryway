"""Constants, settings and small helpers of the backup rounds (stage 8 design, "Timeouts and
limits", "Data model").

Reason codes are fixed strings the web translates; they never carry user text or secrets.
"""

from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field

from ferryway_central.notify import ping
from ferryway_central.notify.ping import PingUrlError
from ferryway_central.settings_store import SettingDef

TICK = timedelta(seconds=10)
"""Scheduler tick (plus wake-ups on round changes and stage 6 transitions)."""
STALL = timedelta(seconds=120)
"""No tick for longer than this: runs during the gap are missed (``central_stalled``)."""
RECONNECT_WINDOW = timedelta(seconds=90)
"""A node without an open channel is waited for until this long after its last frame."""
RETRY_FOLLOW = timedelta(minutes=2)
"""How long an item waits for the stage 6 stale-lock retry of its operation."""
UNKNOWN_CLOSE_AFTER = timedelta(minutes=60)
"""A run whose only open items have been ``unknown`` this long closes."""
START_GIVE_UP = timedelta(minutes=10)
"""A run that still could not start (snapshot of its stacks) this long after it was created is
recorded ``skipped`` (``start_failed``): it is never started late (no grace)."""
HANDOVER_STALE = timedelta(minutes=1)
"""An item still ``handing_over`` after this is resolved by the adoption lookup."""
MISSED_PER_CHECK = 100
"""Missed runs recorded per round per check (the most recent)."""
PING_PENDING_MAX_AGE = timedelta(minutes=30)
"""A ping still pending at startup is sent only for a run that ended less than this ago."""
ON_TIME_MIN_ALERT_AGE = timedelta(minutes=1)
"""``rounds_on_time`` is called only when the newest missed run is at least this old."""
RETENTION = timedelta(days=180)
PURGE_EVERY = timedelta(hours=1)
MAX_ITEMS = 500
PREVIEW_RUNS = 5
SUMMARY_MAX_STACKS = 50
NAME_MAX = 100
PING_URL_MAX = 2048
IDLE_POLL = timedelta(seconds=5)
"""Polling interval of :meth:`ScheduleService.wait_idle`."""

PARALLEL_NODES_CAP = 2
"""Owner decision of 10 Dec: at most 2 nodes work at the same time in one run."""
MAX_PARALLEL_NODES = SettingDef[int](
    "schedule.max_parallel_nodes",
    Annotated[int, Field(ge=1), AfterValidator(lambda v: min(v, PARALLEL_NODES_CAP))],
    2,
)
"""Nodes working at the same time in one run. A value stored before the cap (up to 16, also
in a restored catalog) reads as the cap; the API refuses values above it."""
QUEUE_WAIT_MINUTES = SettingDef[int](
    "schedule.queue_wait_minutes", Annotated[int, Field(ge=5, le=720)], 60
)
"""Longest wait in the stage 6 queue for a round's backup (stage 8 design, Resolved 8)."""
CHECKED_UNTIL = SettingDef[datetime | None]("schedule.checked_until", datetime | None, None)
"""UTC instant up to which the scheduler has looked for runs (exported with the catalog)."""

# --- reason codes -------------------------------------------------------------------------

CENTRAL_OFF = "central_off"
CENTRAL_STALLED = "central_stalled"
CENTRAL_RESTARTED = "central_restarted"
STACK_DELETED = "stack_deleted"
STACK_MISSING = "stack_missing"
STACK_MOVED = "stack_moved"
STACK_BUSY = "stack_busy"
NODE_UNREACHABLE = "node_unreachable"
NODE_REVOKED = "node_revoked"
SCHEDULE_DELETED = "schedule_deleted"
SCHEDULE_DISABLED = "schedule_disabled"
REMOVED_FROM_SCHEDULE = "removed_from_schedule"
RESTORE_IN_PROGRESS = "restore_in_progress"
OUTCOME_UNKNOWN = "outcome_unknown"
QUEUE_EXPIRED = "queue_expired"
ROUND_INACTIVE = "round_inactive"
CANCELLED = "cancelled"
NOT_FOUND = "not_found"
REQUEST_FAILED = "request_failed"
OPERATION_MISSING = "operation_missing"
RECOVERY_HOLD = "recovery_hold"
"""Run due while the rounds are held after a recovery (:mod:`ferryway_central.recovery.hold`)."""
START_FAILED = "start_failed"
"""Run that kept failing to start for :data:`START_GIVE_UP` (an error of the central)."""

ALERTED_SKIPS = frozenset(
    {
        STACK_MISSING,
        STACK_MOVED,
        NODE_REVOKED,
        RESTORE_IN_PROGRESS,
        STACK_BUSY,
        OUTCOME_UNKNOWN,
        NOT_FOUND,
        QUEUE_EXPIRED,
        CENTRAL_RESTARTED,
        REQUEST_FAILED,
    }
)
"""Item skips that raise ``backup_failed`` (reason ``skipped_<code>``): a skipped backup is a
backup that did not happen. ``node_unreachable`` has its own alert; the others (cancelled,
round deleted, disabled or changed, stack deleted) are the user's own choice."""

REFUSAL_REASONS = {
    "backup_already_queued": STACK_BUSY,
    "outcome_unknown": OUTCOME_UNKNOWN,
    "restore_in_progress": RESTORE_IN_PROGRESS,
    "stack_missing": STACK_MISSING,
    "node_revoked": NODE_REVOKED,
    "not_found": NOT_FOUND,
    "recovery_hold": RECOVERY_HOLD,
}
"""Stage 6 refusal codes of ``BackupService.request`` and the item reason they give."""

RESTORE_TYPE = "restore"
"""Stage 10 parent operation type: while one is open on a stack, rounds skip that stack."""
LONG_STACK_TYPES = (
    "migration.precopy",
    "migration.switch",
    "migration.return",
    "migration.cleanup",
)
"""Long operations of later phases that make a stack busy for a round: the four stretches of
a migration (phase 2; never while it waits for the switch or the confirmation). A restore test
(phase 3) is not one: it leaves the stack alone, and a round waits for the node instead."""


def validate_ping_url(url: str) -> str:
    """Stage 7's rule (:func:`ferryway_central.notify.ping.validate_ping_url`: ``http`` or
    ``https``, a host, no fragment, at most 2048 characters, no spaces), plus no control
    characters. A stored URL is always one the ping sender calls. Raises
    :class:`~ferryway_central.notify.ping.PingUrlError` (the message never repeats the URL)."""
    if len(url) > PING_URL_MAX or any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise PingUrlError("the ping URL must be http or https with a host")
    return ping.validate_ping_url(url)


def ping_hint(url: str) -> str:
    """``scheme://host[:port]`` of a valid ping URL: what the API shows (never the path, the
    query or user information, which carry the monitor's token)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme.lower()}://{host}{port}"[:300]
