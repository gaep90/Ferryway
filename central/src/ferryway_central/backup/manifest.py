"""The copy manifest (stage 6 design, "Central: copy model", B4).

Per-item counts come from ``restic ls --json <data snapshot>``, read by the central: regular
files and their sizes per path (a hard link counts once per path), directories without the
mount point itself, symlinks, and every other node type. restic's own ``stats`` counts differ
(B4), so the restore test (phase 3) compares against these numbers under the same rules.
"""

import posixpath
from dataclasses import dataclass, field
from typing import Any

FORMAT = 1
RESTIC_VERSION = "0.20.0"
VOLUMES_ROOT = "/data/volumes/"
BINDS_ROOT = "/data/binds"


def volume_path(name: str) -> str:
    return VOLUMES_ROOT + name


def bind_path(host_path: str) -> str:
    return BINDS_ROOT + host_path


@dataclass
class Item:
    kind: str
    name: str
    path_in_snapshot: str
    regular_files: int = 0
    regular_file_bytes: int = 0
    dirs: int = 0
    symlinks: int = 0
    other_nodes: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "name": self.name,
            "path_in_snapshot": self.path_in_snapshot,
            "regular_files": self.regular_files,
            "regular_file_bytes": self.regular_file_bytes,
            "dirs": self.dirs,
            "symlinks": self.symlinks,
            "other_nodes": self.other_nodes,
        }
        out.update(self.extra)
        return out


def count_items(volumes: list[str], binds: list[str], nodes: list[dict[str, Any]]) -> list[Item]:
    """Counts per volume and bind; each node goes to the item with the longest matching
    path (binds may be nested), nodes outside every item (the ``/data`` ancestors) are
    ignored."""
    items = [Item("volume", v, volume_path(v)) for v in sorted(volumes)]
    items += [Item("bind", b, bind_path(b)) for b in sorted(binds)]
    by_length = sorted(items, key=lambda i: len(i.path_in_snapshot), reverse=True)
    for node in nodes:
        path = node.get("path")
        if not isinstance(path, str):
            continue
        path = posixpath.normpath(path)
        owner = next(
            (
                i
                for i in by_length
                if path == i.path_in_snapshot or path.startswith(i.path_in_snapshot + "/")
            ),
            None,
        )
        if owner is None:
            continue
        kind = node.get("type")
        if kind == "file":
            owner.regular_files += 1
            size = node.get("size")
            owner.regular_file_bytes += size if isinstance(size, int) and size > 0 else 0
        elif kind == "dir":
            if path != owner.path_in_snapshot:
                owner.dirs += 1
        elif kind == "symlink":
            owner.symlinks += 1
        else:
            owner.other_nodes += 1
    return items


SUMMARY_FIELDS = (
    "total_files_processed",
    "total_bytes_processed",
    "data_added",
    "data_added_packed",
)


def build(
    *,
    ferryway_version: str,
    stack: dict[str, Any],
    node: dict[str, Any],
    operation_id: str,
    kind: str,
    created_at: str | None,
    data_snapshot_id: str,
    definition: dict[str, Any] | None,
    complete: bool,
    unreadable_count: int,
    restic_summary: dict[str, Any],
    items: list[Item],
    network_volumes: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "format": FORMAT,
        "ferryway_version": ferryway_version,
        "restic_version": RESTIC_VERSION,
        "stack": stack,
        "node": node,
        "operation_id": operation_id,
        "kind": kind,
        "created_at": created_at,
        "data_snapshot_id": data_snapshot_id,
        "definition": definition,
        "complete": complete,
        "unreadable_count": unreadable_count,
        "restic_summary": {k: restic_summary.get(k, 0) for k in SUMMARY_FIELDS},
        "items": [i.as_dict() for i in items]
        + [{"kind": "network_volume", "recreate_only": True, **v} for v in network_volumes],
    }
