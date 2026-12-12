"""Unknown snapshots: stored, so the "unknown copy" alert is raised once per snapshot, also
across restarts (replaces the in-memory set of stage 6).

Hostname, tags and paths come from the snapshot and are attacker-controlled (a compromised node
may write snapshots with any of them): they are cleaned of control characters, cut to
:data:`MAX_VALUE` characters per value and :data:`MAX_VALUES` values, and only ever shown as plain
text. An unknown snapshot is never counted by retention and never deleted automatically.
"""

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models_maintenance import UnknownSnapshot

MAX_VALUE = 64
MAX_VALUES = 20
_CONTROL = re.compile(
    "[\\x00-\\x1f\\x7f-\\x9f\\u2028\\u2029\\u200b-\\u200f\\u202a-\\u202e\\u2066-\\u2069]"
)
_HEX = re.compile(r"^[0-9a-f]{64}$")


def clean(value: object, limit: int = MAX_VALUE) -> str:
    """Plain text of at most ``limit`` characters, no control or direction marks."""
    return _CONTROL.sub("", str(value))[:limit]


def clean_list(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    return [clean(v) for v in values[:MAX_VALUES]]


def snapshot_id_ok(value: str) -> bool:
    return bool(_HEX.match(value))


def parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def is_open(row: UnknownSnapshot) -> bool:
    """Neither acknowledged, removed nor gone: the alert is open."""
    return row.acknowledged_at is None and row.removed_at is None and row.gone_at is None


async def record(
    db: AsyncSession, repository_id: UUID, snap: Mapping[str, Any], now: datetime
) -> tuple[UnknownSnapshot, bool]:
    """Upsert an unknown snapshot (caller commits). Returns the row and True when the alert
    must be raised: a new row, or one that had gone and came back, never acknowledged nor
    removed."""
    snapshot_id = str(snap.get("id", ""))[:64]
    row = await db.scalar(
        select(UnknownSnapshot).where(
            UnknownSnapshot.repository_id == repository_id,
            UnknownSnapshot.snapshot_id == snapshot_id,
        )
    )
    if row is None:
        row = UnknownSnapshot(
            repository_id=repository_id,
            snapshot_id=snapshot_id,
            snapshot_time=parse_time(snap.get("time")),
            hostname=clean(snap.get("hostname", "")),
            tags=clean_list(snap.get("tags")),
            paths=clean_list(snap.get("paths")),
            first_seen_at=now,
            last_seen_at=now,
        )
        db.add(row)
        await db.flush()
        return row, True
    came_back = row.gone_at is not None
    row.last_seen_at = now
    row.gone_at = None
    return row, came_back and row.acknowledged_at is None and row.removed_at is None


async def mark_gone(
    db: AsyncSession, repository_id: UUID, present: Iterable[str], now: datetime
) -> list[UnknownSnapshot]:
    """Rows of ``repository_id`` absent from the listing ``present`` get ``gone_at``; returns
    those whose alert was still open (to close it)."""
    seen = set(present)
    closed: list[UnknownSnapshot] = []
    for row in await db.scalars(
        select(UnknownSnapshot).where(
            UnknownSnapshot.repository_id == repository_id, UnknownSnapshot.gone_at.is_(None)
        )
    ):
        if row.snapshot_id not in seen:
            was_open = is_open(row)
            row.gone_at = now
            if was_open:
                closed.append(row)
    return closed
