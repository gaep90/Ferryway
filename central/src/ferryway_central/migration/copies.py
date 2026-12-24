"""The catalog rows of the snapshots a migration makes: ``migration.copy`` (kind ``migration``) and
``image.export`` (kind ``image``, one per image). Built in one place for the two paths that
record them: the step that follows the operation's result, and the adoption of a snapshot left
without a row (:meth:`ferryway_central.backup.service.BackupService.adopt_orphan`).

Retention (:mod:`ferryway_central.maintenance.plan`): a copy of an open migration is kept; once
it is final a hot copy, a final copy the migration did not confirm and an image the stack no
longer uses go at the next cleanup.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.backup import model as bm
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation, OperationStatus
from ferryway_central.db.models_operations import BackupCopy, CopyKind, CopyStatus
from ferryway_central.migration import model as m

SNAPSHOT_TYPES = frozenset({m.TYPE_COPY, m.TYPE_IMAGE_EXPORT})
"""Migration operations that write snapshots; their repository is in ``params``."""
_DONE = (None, "none", "unspecified")


def _uuid(text: Any) -> UUID | None:
    try:
        return UUID(str(text))
    except ValueError:
        return None


def repository_of(op: Operation) -> UUID | None:
    return _uuid((op.params or {}).get("repository_id"))


def data_copy(
    op: Operation,
    repository_id: UUID,
    snapshot_id: str,
    now: datetime,
    *,
    listed: Mapping[str, Any] | None = None,
) -> BackupCopy:
    """The row of a ``migration.copy``, ``meta_pending`` until its metadata snapshot is written.

    ``listed``: the snapshot as restic lists it, when it is adopted. Only a final copy whose
    operation succeeded is a cold copy: every other one is marked ``hot`` (the stack may have
    run while it was made, or nobody knows), so it never counts for retention. Without the
    agent's result the copy counts as incomplete."""
    params = op.params or {}
    result = (op.result or {}).get("copy") or {}
    summary = result.get("summary") or {}
    seen = (listed or {}).get("summary") or {}
    cold = params.get("mode") == "final" and op.status == OperationStatus.SUCCEEDED.value
    return BackupCopy(
        stack_id=op.stack_id,
        repository_id=repository_id,
        operation_id=op.id,
        node_id=op.node_id,
        kind=CopyKind.MIGRATION.value,
        data_snapshot_id=snapshot_id,
        snapshot_time=bm.parse_time(str(summary.get("backup_end") or ""))
        or bm.parse_time(str((listed or {}).get("time") or ""))
        or now,
        size_bytes=int(
            summary.get("total_bytes_processed") or seen.get("total_bytes_processed") or 0
        ),
        data_added_bytes=int(summary.get("data_added") or seen.get("data_added") or 0),
        file_count=int(
            summary.get("total_files_processed") or seen.get("total_files_processed") or 0
        ),
        duration_s=float(summary.get("total_duration_s") or 0),
        complete=bool(result.get("complete", listed is None)),
        unreadable_count=int(result.get("unreadable_count") or 0),
        definition_version_id=_uuid(params.get("definition_version_id")),
        status=CopyStatus.META_PENDING.value,
        created_at=now,
        migration_id=op.migration_id,
        hot=not cold,
    )


async def final_full_check(
    db: AsyncSession, last: BackupCopy | None, hot: BackupCopy | None, *, option: bool
) -> str | None:
    """Why the final copy reads every file with the stack stopped; None: it may start from
    ``last``, the newest copy made with the stack stopped (docs/dev/phase2-central-design.md,
    point 38). The rules are those of every backup, whose first pass compares the files with
    its parent: here the first pass is ``hot``, the hot pre-copy, when there is one.

    Without it ``last`` counts only if its own operation read or compared every file. Either
    way nothing says what changed since: the same is accepted in a backup, whose first pass may
    last :data:`.model.PRECOPY_FRESH`, so older than that it is not compared."""
    if option:
        return "option"
    if last is None:
        return "first_copy"
    seen, at = False, last.snapshot_time or last.created_at
    if hot is not None:
        op = await db.get(Operation, hot.operation_id) if hot.operation_id else None
        if op is not None and (op.params or {}).get("parent_snapshot_id") == last.data_snapshot_id:
            found = ((op.result or {}).get("copy") or {}).get("full_check_reason")
            if op.status != OperationStatus.SUCCEEDED.value or found is None:
                return "not_compared"
            if found:
                return "hidden_change" if found == "hidden_change" else "check_failed"
            seen, at = True, hot.snapshot_time or hot.created_at
    if not seen:
        op = await db.get(Operation, last.operation_id) if last.operation_id else None
        result = (op.result if op is not None else None) or {}
        if op is not None and op.type == m.TYPE_COPY:
            seen = "full_check" in (op.params or {})  # a final copy made by these rules
        else:
            seen = bool(result.get("hot") or result.get("full_check"))
    return None if seen and utcnow() - at <= m.PRECOPY_FRESH else "not_compared"


async def lacking(db: AsyncSession, copy: BackupCopy, items: list[dict[str, Any]]) -> list[str]:
    """The volumes and folders of ``items`` that ``copy`` does not hold (left out of the
    backups, or added since). Read from its manifest, or before it is written from what its
    operation was asked to copy; with neither nothing is known to be in it."""
    if copy.manifest is not None:
        held = {str(i.get("name")) for i in copy.manifest.get("items") or []}
    else:
        op = await db.get(Operation, copy.operation_id) if copy.operation_id else None
        params = (op.params if op is not None else None) or {}
        held = {str(n) for k in ("volumes", "binds") for n in params.get(k) or []}
    return [i["source"] for i in items if i["source"] not in held]


def exported_images(op: Operation) -> list[dict[str, Any]]:
    """The images of an ``image.export`` result that have their snapshot. The node is not
    trusted: only references the operation asked for count, each once (an image nobody asked
    for would be loaded on the new node under any tag)."""
    asked = {str(r) for r in (op.params or {}).get("references") or []}
    out = []
    for img in (op.result or {}).get("images") or []:
        reference = str(img.get("reference"))
        if (
            reference in asked
            and bm.snapshot_id_ok(str(img.get("snapshot_id") or ""))
            and img.get("failure") in _DONE
        ):
            asked.discard(reference)
            out.append(img)
    return out


def image_copy(op: Operation, repository_id: UUID, snapshot_id: str, now: datetime) -> BackupCopy:
    """The row of one exported image (P5): ``ok`` at once, no metadata snapshot, no operation
    link (one export makes several). ``image_refs`` is empty for a snapshot the result does
    not name: it is never loaded, and goes at the first cleanup after the migration."""
    img = next((i for i in exported_images(op) if i.get("snapshot_id") == snapshot_id), None)
    refs = (
        [
            {
                "reference": str(img.get("reference")),
                "image_id": str(img.get("image_id") or ""),
                "tar_bytes": int(img.get("tar_bytes") or 0),
                "sha256": str(img.get("sha256") or ""),
            }
        ]
        if img is not None
        else []
    )
    return BackupCopy(
        stack_id=op.stack_id,
        repository_id=repository_id,
        operation_id=None,
        node_id=op.node_id,
        kind=CopyKind.IMAGE.value,
        data_snapshot_id=snapshot_id,
        snapshot_time=now,
        size_bytes=int((img or {}).get("tar_bytes") or 0),
        data_added_bytes=int((img or {}).get("data_added") or 0),
        status=CopyStatus.OK.value,
        created_at=now,
        migration_id=op.migration_id,
        image_refs=refs,
    )
