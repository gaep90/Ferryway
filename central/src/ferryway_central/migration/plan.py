"""Pure helpers of a migration: its items, the ledger of the arrival node, the space needed,
the ``can`` flags and the reverse-proxy reminder. Nothing here reads the database or logs.
"""

from datetime import datetime, timedelta
from typing import Any

from ferryway_central.db.models import Component, ComponentKind, LockedReason
from ferryway_central.db.models_migration import FINAL_STATES, MigrationState
from ferryway_central.migration import model as m

S = MigrationState


def items_of(comps: list[Component]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """(items, system binds, network volumes) of a stack from its present components.

    Every volume and bind folder is migrated, also those excluded from backups (owner question
    14); a bind on the system list is not copied, it must exist on the arrival node; a network
    volume is created again with its options and no data (stage 10 point 18)."""
    items: list[dict[str, Any]] = []
    system: list[str] = []
    network: list[str] = []
    for c in sorted(comps, key=lambda x: (x.kind, x.key)):
        if not c.present or c.kind not in (ComponentKind.VOLUME.value, ComponentKind.BIND.value):
            continue
        if c.locked_reason == LockedReason.SYSTEM_PATH.value:
            system.append(c.key)
            continue
        if c.locked_reason == LockedReason.NETWORK_VOLUME.value:
            network.append(c.key)
            continue
        if c.locked_reason == LockedReason.FERRYWAY.value:
            continue
        items.append(
            {
                "kind": c.kind,
                "source": c.key,
                "target": c.key,
                "excluded": c.included_override is False,
                "size": None,
            }
        )
    return items, system, network


def with_sizes(items: list[dict[str, Any]], source: dict[str, Any] | None) -> list[dict[str, Any]]:
    """P19: item sizes from ``migration.source.check`` (apparent sizes, measured now)."""
    sizes = {
        (str(i.get("kind")), str(i.get("name"))): int(i.get("bytes") or 0)
        for i in (source or {}).get("items") or []
        if i.get("measured")
    }
    out = []
    for it in items:
        size = sizes.get((it["kind"], it["source"]))
        out.append({**it, "size": size if size is not None else it.get("size")})
    return out


def file_binds(source: dict[str, Any] | None) -> list[str]:
    return sorted(
        str(i.get("name"))
        for i in (source or {}).get("items") or []
        if i.get("kind") == "bind" and i.get("is_file")
    )


def space_items(
    items: list[dict[str, Any]], image_sizes: dict[str, int], copy_refs: list[str]
) -> list[dict[str, Any]]:
    """``MigrationSpaceItem`` values: item sizes, images to copy counted twice (P6)."""
    out = [
        {"kind": it["kind"], "name": it["target"], "bytes": int(it.get("size") or 0)}
        for it in items
    ]
    for ref in copy_refs:
        out.append({"kind": "image", "name": ref, "bytes": 2 * int(image_sizes.get(ref) or 0)})
    return out


# --- ledger (P11) ------------------------------------------------------------------------------


def ledger_add(
    ledger: list[dict[str, Any]] | None,
    kind: str,
    name: str,
    *,
    created: bool,
    filled: bool,
    at: datetime,
) -> list[dict[str, Any]]:
    """Add or update one object of the arrival node."""
    out = [dict(e) for e in ledger or []]
    for e in out:
        if e["kind"] == kind and e["name"] == name:
            e["created"] = bool(e.get("created")) or created
            e["filled"] = bool(e.get("filled")) or filled
            e["at"] = at.isoformat()
            return out
    out.append(
        {"kind": kind, "name": name, "created": created, "filled": filled, "at": at.isoformat()}
    )
    return out


def ledger_names(
    ledger: list[dict[str, Any]] | None, kind: str, *, filled: bool = False
) -> list[str]:
    return sorted(
        str(e["name"])
        for e in ledger or []
        if e.get("kind") == kind and (not filled or e.get("filled"))
    )


def ledger_remove(
    ledger: list[dict[str, Any]] | None, removed: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    gone = set(removed)
    return [dict(e) for e in ledger or [] if (e.get("kind"), e.get("name")) not in gone]


def prepared(ledger: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """``MigrationDetail.prepared``: what the migration made on the arrival node."""
    if not ledger:
        return None
    out: dict[str, Any] = {
        "containers": [],
        "volumes": ledger_names(ledger, "volume"),
        "networks": ledger_names(ledger, "network"),
        "images": ledger_names(ledger, "image"),
        "binds": ledger_names(ledger, "bind"),
        "portainer_stack": bool(ledger_names(ledger, "portainer_stack")),
    }
    out["containers"] = ledger_names(ledger, "container")
    return out


# --- can flags --------------------------------------------------------------------------------


def can_flags(
    state: str,
    *,
    admin: bool,
    held: bool,
    step: str | None = None,
    phase: str | None = None,
    stretch_open: bool = False,
    create_sent: bool = False,
    has_prepared: bool = False,
    origin_lost: bool = False,
    cleanup_failed: bool = False,
    unknown_child: bool = False,
    standalone_open: bool = False,
) -> dict[str, bool]:
    """The actions the page offers (computed here, never by the web). False for observers;
    while the central is held after a recovery, only "start on the old node anyway" (the
    stack on the new node may then be the live one: never stopped from here).
    ``standalone_open``: a "start on the old node" or "retry the stop on the new node" of
    this migration has no outcome yet."""
    idle = state in (S.READY.value, S.PRECOPIED.value, S.ROLLED_BACK.value)
    waiting_portainer = phase == "waiting_portainer"
    flags = {
        "cancel": (
            state in (S.CHECKING.value, S.SWITCH_CHECKING.value, S.PRECOPYING.value)
            or idle
            or (
                state == S.SWITCHING.value
                and (
                    (step in m.CANCELLABLE_SWITCH_STEPS and not create_sent)
                    or (waiting_portainer and step == "recreate")
                )
            )
        ),
        "precopy": idle and not stretch_open,
        "switch": state in (S.PRECOPIED.value, S.ROLLED_BACK.value) and not stretch_open,
        "confirm": state == S.PENDING_CONFIRMATION.value and not stretch_open,
        "return": state == S.PENDING_CONFIRMATION.value and not stretch_open,
        "start_origin": state == S.ROLLBACK_FAILED.value and not standalone_open,
        "arrival_stop": state == S.ROLLBACK_FAILED.value and not standalone_open,
        "remove_prepared": has_prepared
        and not stretch_open
        and (state in FINAL_STATES or state == S.ROLLED_BACK.value)
        and state != S.CLOSED.value,
        "close": state in (S.PENDING_CONFIRMATION.value, S.CLEANING.value) and origin_lost,
        "retry": state in (S.CANCELLED.value, S.FAILED.value, S.RETURNED.value),
        "retry_cleanup": state == S.CLEANING.value and cleanup_failed and not stretch_open,
        "portainer_retry": waiting_portainer,
        "check": idle and not stretch_open,
        "edit_choices": idle and not stretch_open,
    }
    if unknown_child:
        flags["confirm"] = False
    if not admin:
        return dict.fromkeys(m.CAN_FLAGS, False)
    if held:
        return {k: (k == "start_origin" and v) for k, v in flags.items()}
    return flags


def waiting_days(state: str, switched_at: datetime | None, now: datetime) -> int | None:
    if state != S.PENDING_CONFIRMATION.value or switched_at is None:
        return None
    return max(0, (now - switched_at) // timedelta(days=1))


# --- reminder (C7) ------------------------------------------------------------------------------


def reminder(
    *,
    old_address: str | None,
    new_address: str | None,
    ports: list[dict[str, Any]],
    fixed: list[dict[str, Any]],
) -> dict[str, Any]:
    """``MigrationDetail.addresses``. A stack whose containers each have their own macvlan
    address and that publishes no port needs no reverse-proxy change (specification)."""
    return {
        "old_address": old_address or None,
        "new_address": new_address or None,
        "ports": [{"port": int(p["port"]), "protocol": str(p["protocol"])} for p in ports],
        "macvlan": [
            {"network": str(a.get("network")), "ip": str(a.get("ipv4") or a.get("ipv6"))}
            for a in fixed
            if a.get("ipv4") or a.get("ipv6")
        ],
    }
