"""The metadata snapshot of a copy, written by the central into the stack's repository
(owner decision of 10 Dec, "single logical copy"; B4).

Tree under ``Settings.metadata_dir`` (``/ferryway``, a tmpfs in the container), backed up with
the data snapshot's host and the tags ``fw-stack``, ``fw-op``, ``fw-kind=meta``:

- ``manifest.json`` (:mod:`.manifest`, counts from ``restic ls`` of the data snapshot);
- ``definition/…`` the definition version used, as the definition download lays it out
  (``compose/<host path>``, Portainer parts), and ``definition/bundle.json``, the whole
  bundle in canonical JSON that the restore reads (stage 10);
- ``docker-description.json``.

restic encrypts the tree; it is removed from the tmpfs right after. One tree at a time (a
process-wide lock). Before writing, an existing metadata snapshot for the operation (found by
tags, for example written just before a crash) is adopted instead of writing a second one.
"""

import asyncio
import hashlib
import io
import json
import logging
import shutil
import zipfile
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from ferryway_central import __version__
from ferryway_central.backup import manifest
from ferryway_central.backup.storage import StorageError
from ferryway_central.db.models import (
    Component,
    ComponentKind,
    DefinitionVersion,
    LockedReason,
    Node,
    Operation,
    Stack,
)
from ferryway_central.db.models_operations import BackupCopy, CopyStatus
from ferryway_central.definitions import bundle as bundles
from ferryway_central.definitions import views
from ferryway_central.restic import ResticError
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

_tree_lock = asyncio.Lock()


class MetadataError(Exception):
    """The metadata snapshot could not be written; the message is safe."""


def _write_tree(root: Path, manifest_doc: dict[str, Any], bundle: dict[str, Any] | None) -> None:
    if root.exists():
        _clear(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    if bundle is None:
        return
    definition = root / "definition"
    definition.mkdir(mode=0o700)
    with zipfile.ZipFile(io.BytesIO(views.archive(bundle))) as zf:
        for info in zf.infolist():
            name = info.filename
            parent = root if name == "docker-description.json" else definition
            target = (parent / name).resolve()
            if not target.is_relative_to(root.resolve()):
                continue  # never outside the tree (paths come from the node's files)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))
    # The whole bundle in canonical JSON: the restore reads it back from here (stage 10,
    # agent restore.BundlePath = /ferryway/definition/bundle.json).
    (definition / "bundle.json").write_bytes(bundles.canonical(bundle))


def _clear(root: Path) -> None:
    """Empty the tree but keep the directory (it may be a tmpfs mount point)."""
    if not root.exists():
        return
    for child in root.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _tag_value(tags: Any, key: str) -> str | None:
    if not isinstance(tags, list):
        return None
    for tag in tags:
        if isinstance(tag, str) and tag.startswith(key + "="):
            return tag.split("=", 1)[1]
    return None


async def write(runtime: Runtime, copy_id: UUID) -> str:
    """Write (or adopt) the metadata snapshot of a copy; returns its id. The copy row is
    updated (``ok`` with the id, or the error and one more attempt). Raises
    :class:`MetadataError`."""
    keys = runtime.keys
    if keys is None:
        raise MetadataError("the master key is not loaded")
    async with runtime.session_factory() as db:
        copy = await db.get(BackupCopy, copy_id)
        if copy is None:
            raise MetadataError("copy not found")
        if copy.status == CopyStatus.OK.value and copy.meta_snapshot_id:
            return copy.meta_snapshot_id
        stack = await db.get(Stack, copy.stack_id)
        node = await db.get(Node, copy.node_id) if copy.node_id else None
        op = await db.get(Operation, copy.operation_id) if copy.operation_id else None
        version: DefinitionVersion | None = None
        if copy.definition_version_id is not None:
            version = await db.get(DefinitionVersion, copy.definition_version_id)
        if version is None and stack is not None:
            version = await bundles.latest(db, stack.id)
        params = (op.params or {}) if op is not None else {}
        network_volumes = []
        if stack is not None:
            network_volumes = [
                {"name": c.key, "driver": (c.summary or {}).get("driver")}
                for c in await db.scalars(
                    select(Component).where(
                        Component.stack_id == stack.id,
                        Component.kind == ComponentKind.VOLUME.value,
                        Component.locked_reason == LockedReason.NETWORK_VOLUME.value,
                    )
                )
            ]
        parent = await db.scalar(
            select(BackupCopy.meta_snapshot_id)
            .where(
                BackupCopy.stack_id == copy.stack_id,
                BackupCopy.repository_id == copy.repository_id,
                BackupCopy.meta_snapshot_id.is_not(None),
            )
            .order_by(BackupCopy.created_at.desc())
            .limit(1)
        )
        bundle = bundles.decrypt(keys, version) if version is not None else None
        op_tag = str(copy.operation_id) if copy.operation_id else str(copy.id)
        host = str(copy.node_id) if copy.node_id else ""
        snapshot_time = copy.snapshot_time
        data_id = copy.data_snapshot_id
        stack_doc = {"id": str(copy.stack_id), "name": stack.name if stack else None}
        node_doc = {"id": host or None, "name": node.name if node else None}
        kind, complete, unreadable = copy.kind, copy.complete, copy.unreadable_count
        repository_id = copy.repository_id
        stack_tag = f"fw-stack={copy.stack_id}"
        summary = (op.result or {}).get("summary", {}) if op is not None else {}
        definition_doc = (
            {
                "version": version.version,
                "source": version.source,
                "sha256": hashlib.sha256(bundles.canonical(bundle)).hexdigest()
                if bundle is not None
                else None,
            }
            if version is not None
            else None
        )
    try:
        restic = runtime.backup_storage.restic(repository_id)
        existing = await restic.snapshots([f"fw-op={op_tag}", "fw-kind=meta"])
        if existing:
            snapshot_id = str(existing[0].get("id", ""))
            items: list[manifest.Item] = []
            doc = None
        else:
            nodes = await restic.ls(data_id)
            items = manifest.count_items(
                list(params.get("volumes") or []), list(params.get("binds") or []), nodes
            )
            doc = manifest.build(
                ferryway_version=__version__,
                stack=stack_doc,
                node=node_doc,
                operation_id=op_tag,
                kind=kind,
                created_at=snapshot_time.isoformat() if snapshot_time else None,
                data_snapshot_id=data_id,
                definition=definition_doc,
                complete=complete,
                unreadable_count=unreadable,
                restic_summary=summary,
                items=items,
                network_volumes=network_volumes,
            )
            root = runtime.settings.metadata_dir
            async with _tree_lock:
                try:
                    await asyncio.to_thread(_write_tree, root, doc, bundle)
                    result = await restic.backup(
                        root,
                        host=host,
                        tags=[stack_tag, f"fw-op={op_tag}", "fw-kind=meta"],
                        parent=parent,
                    )
                finally:
                    await asyncio.to_thread(_clear, root)
            snapshot_id = str(result.get("snapshot_id", ""))
        if not snapshot_id:
            raise MetadataError("restic reported no snapshot id")
    except (ResticError, StorageError, OSError) as err:
        message = "the metadata tree could not be written" if isinstance(err, OSError) else str(err)
        await _record(runtime, copy_id, None, message, None)
        raise MetadataError(message) from None
    await _record(runtime, copy_id, snapshot_id, None, doc)
    return snapshot_id


async def _record(
    runtime: Runtime,
    copy_id: UUID,
    snapshot_id: str | None,
    error: str | None,
    doc: dict[str, Any] | None,
) -> None:
    async with runtime.session_factory() as db:
        copy = await db.get(BackupCopy, copy_id)
        if copy is None:
            return
        copy.meta_attempts = (copy.meta_attempts or 0) + 1
        if snapshot_id:
            copy.meta_snapshot_id = snapshot_id[:64]
            copy.status = CopyStatus.OK.value
            copy.meta_error = None
            if doc is not None:
                copy.manifest = doc
        else:
            copy.meta_error = (error or "failed")[:512]
        await db.commit()


__all__ = ["MetadataError", "write"]
