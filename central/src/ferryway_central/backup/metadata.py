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
process-wide lock). Before writing, the data snapshot the node reported is checked (tags
``fw-op``/``fw-kind=data``/``fw-stack`` and host); an existing metadata snapshot for the operation
(found by tags, for example written just before a crash) is adopted instead of writing a second
one only when its manifest and bundle are the central's (a node knows the tags and the password).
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
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy, CopyStatus
from ferryway_central.definitions import bundle as bundles
from ferryway_central.definitions import views
from ferryway_central.restic import ResticError
from ferryway_central.runtime import Runtime

log = logging.getLogger(__name__)

_tree_lock = asyncio.Lock()


class MetadataError(Exception):
    """The metadata snapshot could not be written; the message is safe."""


class DataSnapshotMismatchError(MetadataError):
    """The node reported a data snapshot that is not its own for this operation (another
    copy's, or one with other tags or another host): the copy must not be kept."""


async def _dump_json(restic: Any, snapshot_id: str, path: str) -> Any:
    try:
        return json.loads(await restic.dump(snapshot_id, path))
    except (ResticError, StorageError, ValueError):
        return None


async def _adoptable(
    restic: Any,
    snap: dict[str, Any],
    root: Path,
    host: str,
    data_id: str,
    op_tag: str,
    definition_doc: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """The manifest of an existing metadata snapshot when it is what the central would have
    written for this copy (host, data snapshot, operation, definition and the bundle's
    SHA-256); None otherwise."""
    snapshot_id = str(snap.get("id", ""))
    if str(snap.get("hostname", "")) != host or not snapshot_id:
        return None
    doc = await _dump_json(restic, snapshot_id, f"{root}/manifest.json")
    if (
        not isinstance(doc, dict)
        or doc.get("data_snapshot_id") != data_id
        or doc.get("operation_id") != op_tag
        or doc.get("definition") != definition_doc
    ):
        return None
    if definition_doc is not None:
        try:
            raw = await restic.dump(snapshot_id, f"{root}/definition/bundle.json")
        except (ResticError, StorageError):
            return None
        if hashlib.sha256(raw).hexdigest() != definition_doc.get("sha256"):
            return None
    return doc


UNEXPECTED = "the metadata snapshot could not be written (unexpected error, see the log)"
"""Safe message of an attempt that failed with an error other than :class:`MetadataError`."""


async def record_failure(runtime: Runtime, copy_id: UUID, message: str) -> None:
    """Count a failed attempt (an unexpected error raised outside :func:`write`'s own
    handling)."""
    await _record(runtime, copy_id, None, message, None)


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


async def write_empty_data(
    runtime: Runtime, repository_id: UUID, *, host: str, stack_id: UUID, op_tag: str
) -> dict[str, Any]:
    """The data snapshot of a definition-only copy (owner decision of 11 Dec): an empty tree,
    tagged and hosted as the agent tags its own (``fw-stack``, ``fw-op``, ``fw-kind=data``,
    ``fw-node``, host = the node's id; the tree is the central's emptied metadata folder, not
    the agent's ``/data``), so retention, the orphan scan, the check and a recovery see an ordinary
    copy. One already written for the operation (a crash before its result was stored) is
    reused. Returns restic's summary with ``snapshot_id``; raises ``ResticError``,
    ``StorageError`` or ``OSError``."""
    restic = runtime.backup_storage.restic(repository_id)
    stack_tag = f"fw-stack={stack_id}"
    for snap in await restic.snapshots([f"fw-op={op_tag}", "fw-kind=data"]):
        if str(snap.get("hostname", "")) == host and stack_tag in (snap.get("tags") or []):
            return {"snapshot_id": str(snap.get("id", "")), "reused": True}
    root = runtime.settings.metadata_dir
    async with _tree_lock:
        await asyncio.to_thread(_empty_tree, root)
        return dict(
            await restic.backup(
                root,
                host=host,
                tags=[stack_tag, f"fw-op={op_tag}", "fw-kind=data", f"fw-node={host}"],
                parent=None,
            )
        )


def _empty_tree(root: Path) -> None:
    _clear(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)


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
                BackupCopy.status.in_(LIVE_COPY_STATES),  # stage 9: never a forgotten one
            )
            .order_by(BackupCopy.created_at.desc())
            .limit(1)
        )
        bundle = bundles.decrypt(keys, version) if version is not None else None
        op_tag = str(copy.operation_id) if copy.operation_id else str(copy.id)
        # A copy whose operation was purged, or whose node was removed, has nothing left to
        # check its data snapshot against.
        op_known = copy.operation_id is not None and copy.node_id is not None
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
    root = runtime.settings.metadata_dir
    try:
        restic = runtime.backup_storage.restic(repository_id)
        # The data snapshot must be this operation's, written by this node for this stack:
        # a node could report the id of an older copy (retention would then forget both
        # through one id) or of a snapshot it wrote with other tags.
        data = await restic.snapshots([f"fw-op={op_tag}", "fw-kind=data"]) if op_known else []
        if op_known and not any(
            str(snap.get("id", "")) == data_id
            and str(snap.get("hostname", "")) == host
            and stack_tag in (snap.get("tags") or [])
            for snap in data
        ):
            raise DataSnapshotMismatchError(
                "the data snapshot reported by the node is not this operation's"
            )
        snapshot_id = ""
        doc = None
        # A metadata snapshot already tagged for the operation (written just before a crash)
        # is adopted only when its content is the central's: the node knows the operation
        # id and the repository password, and could have written one itself.
        for snap in await restic.snapshots([f"fw-op={op_tag}", "fw-kind=meta"]):
            found = await _adoptable(restic, snap, root, host, data_id, op_tag, definition_doc)
            if found is not None:
                snapshot_id, doc = str(snap.get("id", "")), found
                break
            log.warning(
                "metadata snapshot %s of copy %s not adopted: its content is not the central's",
                str(snap.get("id", ""))[:12],
                copy_id,
            )
        if not snapshot_id:
            nodes = await restic.ls(data_id)
            items: list[manifest.Item] = manifest.count_items(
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
    except DataSnapshotMismatchError:
        await _record(runtime, copy_id, None, "data_snapshot_mismatch", None)
        raise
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


__all__ = ["UNEXPECTED", "DataSnapshotMismatchError", "MetadataError", "record_failure", "write"]
