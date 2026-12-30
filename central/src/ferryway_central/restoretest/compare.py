"""What a restore test restores and how its outcome is judged against the copy's manifest."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Expected:
    """One item to restore, with the counts its manifest promises."""

    kind: str
    source: str
    files: int
    bytes: int
    symlinks: int
    dirs: int
    dirs_max: int
    """Above ``dirs`` when a nested bind may be a single file or a folder with one file: the
    manifest does not tell them apart, and only a folder adds one."""


def _n(item: dict[str, Any], key: str) -> int:
    value = item.get(key)
    return value if isinstance(value, int) and value > 0 else 0


def _below(path: str, folder: str) -> bool:
    return path != folder and path.startswith(folder.rstrip("/") + "/")


def _may_be_file(item: dict[str, Any]) -> bool:
    others = sum(_n(item, k) for k in ("dirs", "symlinks", "other_nodes"))
    # One node and nothing else: a file, or a socket or another special file.
    return _n(item, "regular_files") + others == 1 and not _n(item, "dirs")


def expected_items(manifest: dict[str, Any] | None) -> list[Expected]:
    """Volumes and outer bind folders of a copy. The manifest gives a nested bind its own
    counts, while restoring the outer folder brings the nested one too: they are added up."""
    items = [i for i in (manifest or {}).get("items") or [] if isinstance(i, dict)]
    binds = [i for i in items if i.get("kind") == "bind"]
    out: list[Expected] = []
    for item in items:
        kind, name = item.get("kind"), str(item.get("name") or "")
        if kind not in ("volume", "bind") or not name:
            continue
        nested: list[dict[str, Any]] = []
        if kind == "bind":
            if any(_below(name, str(b.get("name"))) for b in binds):
                continue
            nested = [b for b in binds if _below(str(b.get("name")), name)]
        group = [item, *nested]
        folders = sum(not _may_be_file(b) for b in nested)
        dirs = sum(_n(i, "dirs") for i in group)
        out.append(
            Expected(
                kind=str(kind),
                source=name,
                files=sum(_n(i, "regular_files") for i in group),
                bytes=sum(_n(i, "regular_file_bytes") for i in group),
                symlinks=sum(_n(i, "symlinks") for i in group),
                dirs=dirs + folders,
                dirs_max=dirs + len(nested),
            )
        )
    return out


def differs(expected: list[Expected], restored: list[dict[str, Any]]) -> str | None:
    """The first item (``kind:source``) whose restored counts are not the manifest's, None when
    all match. ``restored``: the items of the agent's result, in the order they were sent."""
    for i, want in enumerate(expected):
        got = restored[i] if i < len(restored) else {}
        same = (
            got.get("source") == want.source
            and got.get("done") is True
            and _n(got, "regular_files") == want.files
            and _n(got, "regular_file_bytes") == want.bytes
            and _n(got, "symlinks") == want.symlinks
            and want.dirs <= _n(got, "dirs") <= want.dirs_max
        )
        if not same:
            return f"{want.kind}:{want.source}"
    return None
