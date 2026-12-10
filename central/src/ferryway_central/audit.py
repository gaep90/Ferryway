"""Append-only audit log: who, what, when, from where, with which outcome.

Write with :func:`record` inside the caller's transaction; there is no update function.
``detail`` must never carry secrets: keys that look like secrets are rejected. Read with
:func:`query`, export with :func:`export_csv` / :func:`export_json`, expire with
:func:`purge_older_than` (called by :func:`ferryway_central.maintenance.purge_expired`).
"""

import csv
import io
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, CursorResult, Select, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.models import AuditEntry, Outcome

SYSTEM = "system"
"""Actor of automatic operations."""

_SECRET_MARKERS = (
    "password",
    "secret",
    "token",
    "otp",
    "recovery",
    "master_key",
    "private_key",
    "setup_code",
    "credential",
    "cookie",
)


class AuditDetailError(ValueError):
    """``detail`` contains a key that looks like a secret."""


def _check_detail(detail: Mapping[str, Any], path: str = "") -> None:
    for key, value in detail.items():
        lowered = str(key).lower()
        if any(marker in lowered for marker in _SECRET_MARKERS):
            raise AuditDetailError(f"audit detail key not allowed: {path}{key}")
        if isinstance(value, Mapping):
            _check_detail(value, f"{path}{key}.")


async def record(
    session: AsyncSession,
    *,
    action: str,
    outcome: Outcome | str = Outcome.SUCCESS,
    actor: UUID | str = SYSTEM,
    actor_name: str | None = None,
    target: str | None = None,
    ip: str | None = None,
    detail: Mapping[str, Any] | None = None,
    at: datetime | None = None,
) -> AuditEntry:
    """Append an entry (added to ``session``; the caller commits with its own changes).

    ``action`` is dotted (``user.create``); ``actor`` is a user id or :data:`SYSTEM`.
    """
    outcome = Outcome(outcome)
    if detail:
        _check_detail(detail)
    entry = AuditEntry(
        at=at or utcnow(),
        actor=str(actor),
        actor_name=actor_name,
        action=action,
        target=target,
        ip=ip,
        outcome=outcome.value,
        detail=dict(detail) if detail else None,
    )
    session.add(entry)
    await session.flush()
    return entry


@dataclass(frozen=True)
class AuditFilter:
    """``actor`` matches the actor id or the actor name; ``since`` inclusive, ``until``
    exclusive."""

    actor: str | None = None
    action: str | None = None
    outcome: Outcome | None = None
    since: datetime | None = None
    until: datetime | None = None

    def conditions(self) -> list[ColumnElement[bool]]:
        cond: list[ColumnElement[bool]] = []
        if self.actor is not None:
            # A user id, "system", or a username (case-insensitive, as at sign-in).
            cond.append(
                or_(
                    AuditEntry.actor == self.actor,
                    func.lower(AuditEntry.actor_name) == self.actor.lower(),
                )
            )
        if self.action is not None:
            cond.append(AuditEntry.action == self.action)
        if self.outcome is not None:
            cond.append(AuditEntry.outcome == Outcome(self.outcome).value)
        if self.since is not None:
            cond.append(AuditEntry.at >= self.since)
        if self.until is not None:
            cond.append(AuditEntry.at < self.until)
        return cond


def _select(flt: AuditFilter) -> Select[AuditEntry]:
    return (
        select(AuditEntry)
        .where(*flt.conditions())
        .order_by(AuditEntry.at.desc(), AuditEntry.id.desc())
    )


async def query(
    session: AsyncSession, flt: AuditFilter | None = None, *, limit: int = 50, offset: int = 0
) -> tuple[list[AuditEntry], int]:
    """A page of entries, newest first, and the total matching ``flt``."""
    flt = flt or AuditFilter()
    total = await session.scalar(
        select(func.count()).select_from(AuditEntry).where(*flt.conditions())
    )
    rows = await session.scalars(_select(flt).limit(limit).offset(offset))
    return list(rows), int(total or 0)


EXPORT_FIELDS = ("id", "at", "actor", "actor_name", "action", "target", "ip", "outcome", "detail")


def entry_dict(entry: AuditEntry) -> dict[str, Any]:
    """JSON-ready representation of an entry."""
    return {
        "id": str(entry.id),
        "at": entry.at.isoformat(),
        "actor": entry.actor,
        "actor_name": entry.actor_name,
        "action": entry.action,
        "target": entry.target,
        "ip": entry.ip,
        "outcome": entry.outcome,
        "detail": entry.detail,
    }


def _csv_cell(value: Any) -> str:
    text = "" if value is None else value if isinstance(value, str) else json.dumps(value)
    # Neutralise spreadsheet formula injection (OWASP "CSV Injection").
    if text and text[0] in "=+-@\t\r":
        text = "'" + text
    return text


async def export_csv(session: AsyncSession, flt: AuditFilter | None = None) -> str:
    """All matching entries as CSV (header + rows, newest first)."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(EXPORT_FIELDS)
    for entry in await session.scalars(_select(flt or AuditFilter())):
        row = entry_dict(entry)
        writer.writerow([_csv_cell(row[f]) for f in EXPORT_FIELDS])
    return buf.getvalue()


async def export_json(session: AsyncSession, flt: AuditFilter | None = None) -> str:
    """All matching entries as a JSON array (newest first)."""
    rows = await session.scalars(_select(flt or AuditFilter()))
    return json.dumps([entry_dict(e) for e in rows], ensure_ascii=False)


async def purge_older_than(session: AsyncSession, cutoff: datetime) -> int:
    """Delete entries with ``at < cutoff``; returns the count."""
    result = await session.execute(delete(AuditEntry).where(AuditEntry.at < cutoff))
    assert isinstance(result, CursorResult)
    return int(result.rowcount)
