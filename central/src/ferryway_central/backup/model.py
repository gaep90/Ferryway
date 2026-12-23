"""Constants and small helpers shared by the backup modules: types, steps, states, the
mapping of agent outcomes and failures, the safe result summary."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from ferryway_central.channel.protocol import clean_text
from ferryway_central.db.models import OperationStatus
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

TYPE_BACKUP = "backup"
STEPS = ("prepare", "hot", "stop", "copy", "start", "health", "metadata", "close")
AGENT_STEPS = frozenset({"prepare", "hot", "stop", "copy", "start", "health"})
STEP_STATES = frozenset({"running", "done", "failed", "skipped"})

OPEN = (OperationStatus.PENDING.value, OperationStatus.SENT.value, OperationStatus.RUNNING.value)
ACTIVE = (*OPEN, OperationStatus.UNKNOWN.value)
"""Not final: an ``unknown`` operation keeps its locks and blocks a new backup of its stack."""
IN_FLIGHT = (
    OperationStatus.SENT.value,
    OperationStatus.RUNNING.value,
    OperationStatus.UNKNOWN.value,
)
FINAL = (
    OperationStatus.SUCCEEDED.value,
    OperationStatus.FAILED.value,
    OperationStatus.CANCELLED.value,
    OperationStatus.SKIPPED.value,
)

QUEUE_DEADLINE = timedelta(hours=12)
"""A queued backup that could not start within this time is ``skipped`` (``queue_expired``)."""
DELIVERY_DEADLINE = timedelta(minutes=5)
ADMISSION_GRACE = timedelta(seconds=180)
"""After the delivery deadline, how long the agent may still be admitting an operation it
received in time before writing the journal entry: its Docker scan and its volume check run
one after the other, each bounded by the agent's scan timeout (60 s), so up to 120 s, plus a
margin. Until then an operation absent from a ``Resync`` may still be starting, so it is not
sent again."""
BUSY_RETRY = timedelta(seconds=30)
SILENCE = timedelta(seconds=90)
"""No frame from the node for this long: an operation sent or running becomes ``unknown``."""
UNKNOWN_ALERT_AFTER = timedelta(hours=1)
META_RETRY_EVERY = timedelta(minutes=10)
ORPHAN_SCAN_WINDOW = timedelta(days=7)
READ_WAIT = timedelta(minutes=3)
"""Longest wait for the inventory and definition reads of the preparation."""
RETENTION = timedelta(days=180)
"""Final operations, their steps and logs expire after this (specification, data model)."""
PURGE_EVERY = timedelta(hours=1)
HOT_LIMIT = timedelta(hours=24)
"""Longest first pass, with the stack running (owner decision of 23 Dec: every backup reads the
data once before the stop). The downtime limit counts only from the stop."""
SPEED_SAMPLES = 20
"""Latest first passes of a node whose speed is averaged."""
FULL_CHECK_REASONS = frozenset({"first_copy", "option", "hidden_change", "check_failed"})
"""Why the node read every file again while the stack was stopped."""
MAX_LOG_LINES = 10_000
MAX_LOG_TEXT = 1024
UNREADABLE_SHOWN = 100

_FAILURE_PREFIX = "BACKUP_FAILURE_"
_HEX = frozenset("0123456789abcdef")


def snapshot_id_ok(value: str) -> bool:
    """A full restic snapshot id: 64 lowercase hex characters."""
    return len(value) == 64 and set(value) <= _HEX


def failure_code(value: int) -> str:
    """``BackupFailure`` as a short code (``restart_unhealthy``); unknown values give
    ``unknown``."""
    try:
        name = str(pb.BackupFailure.Name(value))
    except ValueError:
        return "unknown"
    return name.removeprefix(_FAILURE_PREFIX).lower()


def outcome_state(outcome: int) -> str:
    if outcome == pb.OPERATION_OUTCOME_SUCCEEDED:
        return OperationStatus.SUCCEEDED.value
    if outcome == pb.OPERATION_OUTCOME_CANCELLED:
        return OperationStatus.CANCELLED.value
    return OperationStatus.FAILED.value


def ms_time(ms: int) -> datetime | None:
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def iso(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None


def parse_time(text: str) -> datetime | None:
    """RFC 3339 as restic prints it (nanoseconds cut to microseconds)."""
    text = text.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    head, sep, rest = text.partition(".")
    if sep:
        digits = ""
        for ch in rest:
            if not ch.isdigit():
                break
            digits += ch
        text = f"{head}.{digits[:6].ljust(6, '0')}{rest[len(digits) :]}"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _summary(s: pb.BackupResticSummary) -> dict[str, Any]:
    return {
        "files_new": s.files_new,
        "files_changed": s.files_changed,
        "files_unmodified": s.files_unmodified,
        "total_files_processed": s.total_files_processed,
        "total_bytes_processed": s.total_bytes_processed,
        "data_added": s.data_added,
        "data_added_packed": s.data_added_packed,
        "total_duration_s": s.total_duration_s,
        "backup_start": clean_text(s.backup_start, 64),
        "backup_end": clean_text(s.backup_end, 64),
    }


def data_added(br: pb.BackupResult) -> int:
    """New data in the repository: nearly all of it arrives with the first pass."""
    return int(br.summary.data_added + br.hot_summary.data_added)


def measured_speed(results: Iterable[dict[str, Any] | None]) -> float | None:
    """Bytes per second of the first passes in these operation results; None without one."""
    size = seconds = 0.0
    for result in results:
        hot = (result or {}).get("hot") or {}
        if hot.get("total_bytes_processed") and hot.get("total_duration_s"):
            size += hot["total_bytes_processed"]
            seconds += hot["total_duration_s"]
    return size / seconds if seconds else None


def result_summary(outcome: int, detail: str, br: pb.BackupResult | None) -> dict[str, Any]:
    """The safe summary of an agent result stored on the operation and shown by the API:
    names, codes, counts and times only (the agent never sends secrets in a result; text is
    cleaned and bounded again here)."""
    out: dict[str, Any] = {
        "outcome": outcome_state(outcome),
        "detail": clean_text(detail, 512),
    }
    if br is None:
        return out
    out.update(
        {
            "failure": failure_code(br.failure),
            "snapshot_id": clean_text(br.snapshot_id, 64),
            "stack_touched": br.stack_touched,
            "stopped_at": iso(ms_time(br.stopped_at_unix_ms)),
            "started_at": iso(ms_time(br.started_at_unix_ms)),
            "healthy_at": iso(ms_time(br.healthy_at_unix_ms)),
            "downtime_ms": br.downtime_ms if br.stack_touched else None,
            "complete": br.complete,
            "unreadable": [clean_text(p, 512) for p in list(br.unreadable)[:UNREADABLE_SHOWN]],
            "unreadable_count": br.unreadable_count,
            "restic_exit_code": br.restic_exit_code,
            "stale_lock_possible": br.stale_lock_possible,
            "summary": _summary(br.summary),
            "hot": _summary(br.hot_summary) if br.hot_snapshot_id else None,
            "full_check": br.full_check_reason
            if br.full_check_reason in FULL_CHECK_REASONS
            else None,
            "containers": [
                {
                    "name": clean_text(c.name, 255),
                    "was_running": c.was_running,
                    "status": clean_text(c.status, 32),
                    "health": clean_text(c.health, 32),
                    "restart_count": c.restart_count,
                    "last_health_output": clean_text(c.last_health_output, 256),
                    "up": c.up,
                    "started_by_agent": c.started_by_agent,
                }
                for c in list(br.containers)[:200]
            ],
            "warnings": [clean_text(w, 64) for w in list(br.warnings)[:50]],
        }
    )
    return out


def display_state(status: str) -> str:
    """API name of a stored state: ``pending`` is the specification's "waiting"."""
    return "waiting" if status == OperationStatus.PENDING.value else status
