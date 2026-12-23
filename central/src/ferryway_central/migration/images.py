"""The copies an ``image.export`` made. The node that ran it may be compromised: what its result
says is compared with what was asked and with what the repository really lists before anything is
recorded, loaded on the new node or, at the end, forgotten by retention."""

import logging
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from ferryway_central import audit
from ferryway_central.backup.storage import StorageError
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_operations import BackupCopy, CopyKind
from ferryway_central.migration import copies as mc
from ferryway_central.restic import ResticError

if TYPE_CHECKING:
    from ferryway_central.migration.service import MigrationService

log = logging.getLogger(__name__)


async def record(svc: "MigrationService", mid: UUID, child: Operation) -> bool:
    """One ``image`` copy per exported image (P5): ``ok`` at once, no metadata snapshot. False
    when the result does not hold: an image is missing, or a snapshot is not the one this
    operation wrote for this stack on that node (alert "unknown copy")."""
    repo_id = mc.repository_of(child)
    images = mc.exported_images(child)
    asked = {str(r) for r in (child.params or {}).get("references") or []}
    if repo_id is None or {str(i["reference"]) for i in images} != asked:
        log.warning("migration %s: the export lacks an image that was asked for", mid)
        return False
    try:
        foreign = await _foreign(svc, repo_id, child, images)
    except (ResticError, StorageError) as err:
        log.warning("migration %s: image snapshots not listed (%s)", mid, err.code)
        return False
    if foreign:
        await _refuse(svc, repo_id, child, foreign)
        return False
    now = utcnow()
    ids: list[str] = []
    async with svc.runtime.session_factory() as db:
        for img in images:
            snapshot = str(img["snapshot_id"])
            copy = mc.image_copy(child, repo_id, snapshot, now)
            try:
                async with db.begin_nested():
                    db.add(copy)
                    await db.flush()
                ids.append(str(copy.id))
            except IntegrityError:
                # Recorded by an earlier pass of this step, or by the orphan scan.
                found = await db.scalar(_same(repo_id, snapshot, child))
                if found is None:
                    return False
                ids.append(str(found))
        mig = await db.get(StackMigration, mid, with_for_update=True)
        assert mig is not None
        mig.image_copy_ids = sorted({*(mig.image_copy_ids or []), *ids})
        await db.commit()
    return True


def _same(repo_id: UUID, snapshot: str, child: Operation) -> Any:
    return select(BackupCopy.id).where(
        BackupCopy.repository_id == repo_id,
        BackupCopy.data_snapshot_id == snapshot,
        BackupCopy.kind == CopyKind.IMAGE.value,
        BackupCopy.migration_id == child.migration_id,
    )


async def _foreign(
    svc: "MigrationService", repo_id: UUID, child: Operation, images: list[dict[str, Any]]
) -> list[str]:
    """The reported snapshots that are not this operation's own images: with other tags or
    another host in the repository, or already known as the data or metadata of a copy."""
    if not images:
        return []
    restic = svc.runtime.backup_storage.restic(repo_id)
    stack_tag = f"fw-stack={child.stack_id}"
    real = {
        str(s.get("id", ""))
        for s in await restic.snapshots([f"fw-op={child.id}", "fw-kind=image"])
        if str(s.get("hostname", "")) == str(child.node_id) and stack_tag in (s.get("tags") or [])
    }
    out = []
    async with svc.runtime.session_factory() as db:
        for img in images:
            snapshot = str(img["snapshot_id"])
            known = await db.scalar(
                select(BackupCopy.id)
                .where(
                    or_(
                        BackupCopy.data_snapshot_id == snapshot,
                        BackupCopy.meta_snapshot_id == snapshot,
                    ),
                    BackupCopy.id.not_in(_same(repo_id, snapshot, child)),
                )
                .limit(1)
            )
            if snapshot not in real or known is not None:
                out.append(snapshot)
    return out


async def _refuse(
    svc: "MigrationService", repo_id: UUID, child: Operation, snapshots: list[str]
) -> None:
    """As a backup whose data snapshot is not its own: written down, and the alert."""
    async with svc.runtime.session_factory() as db:
        await audit.record(
            db,
            action="backup.copy_refused",
            outcome="failure",
            target=f"repository:{repo_id}",
            detail={"operation": str(child.id), "reason": "image_snapshot_mismatch"},
        )
        await db.commit()
    log.warning("operation %s: a reported image snapshot is not its own: refused", child.id)
    if svc.runtime.backups is not None:
        for snapshot in snapshots:
            await svc.runtime.backups.unknown_copy(repo_id, snapshot, str(child.id))
