"""What the clean-up leaves on the old node (P27), for the page to list: never deleted by
Ferryway, or kept by the agent with its reason."""

from typing import Any

from ferryway_central.db.models_migration import StackMigration
from ferryway_central.definitions.process import PORTAINER_PATH


def compose_folder(bundle: dict[str, Any] | None) -> str | None:
    """The folder of the stack's Compose file on the old node (None: a stack of Portainer,
    which keeps its files in its own data, or one without a Compose file)."""
    bundle = bundle or {}
    compose = bundle.get("compose")
    if bundle.get("portainer") or not isinstance(compose, dict):
        return None
    folder = str(compose.get("working_dir") or "")
    return None if PORTAINER_PATH.match(folder) else folder or None


def merged(before: list[dict[str, Any]] | None, now: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The agent's objects of a removal and of its repeats: the last state of each, except that
    one removed earlier stays "removed" (the repeat finds it gone)."""
    out = {(o["kind"], o["name"]): o for o in before or []}
    for o in now:
        old = out.get((o["kind"], o["name"]))
        if not (old and old["state"] == "removed" and o["state"] == "already_gone"):
            out[(o["kind"], o["name"])] = o
    return list(out.values())


def kept(mig: StackMigration, folder: str | None) -> list[dict[str, str]]:
    source = ((mig.preflight or {}).get("facts") or {}).get("source") or {}
    removed = mig.removed or {}
    out = [
        {"kind": o["kind"], "name": o["name"], "reason": o.get("reason") or "not_removed"}
        for o in removed.get("objects") or []
        if o.get("state") == "kept"
    ]
    out += [
        {"kind": "bind", "name": i["source"], "reason": "bind"}
        for i in mig.items
        if i["kind"] == "bind"
    ]
    out += [
        {"kind": "network", "name": str(n["spec"]["name"]), "reason": "external_network"}
        for n in source.get("networks") or []
        if n.get("external") and (n.get("spec") or {}).get("name")
    ]
    out += [
        {"kind": "image", "name": str(i["reference"]), "reason": "image"}
        for i in source.get("images") or []
        if i.get("reference")
    ]
    if folder:
        out.append({"kind": "compose_folder", "name": folder, "reason": "compose_folder"})
    out += removed.get("elsewhere") or []
    first: dict[tuple[str, str], dict[str, str]] = {}
    for k in out:
        first.setdefault((k["kind"], k["name"]), k)
    return list(first.values())
