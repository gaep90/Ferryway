"""Catalogue update from an assembled inventory (one transaction, the caller commits).

- Stacks: one per ``InvStack``; key ``compose:<project>`` or ``container:<name>``. A
  standalone container keeps its stack by container ID first (renames, swaps and chained
  renames in one inventory), by name second (a container recreated with the same name gets a
  new ID). A missing stack that holds the name a renamed container takes is re-keyed
  ``container:<name>@<12 hex of its last container ID>``. Stacks absent from the inventory
  become ``missing`` (never deleted).
- Components: containers; volumes, binds, networks and images used by the containers. Absent
  ones get ``present = false``. Binds on the system list, and local volumes backed by such a
  directory (``bind_backed`` with a system ``device``), are locked (``system_path``); NFS,
  CIFS and plugin volumes are locked (``network_volume``: recreated from the definition, never
  copied). Overrides chosen by the user survive rediscovery.
- Volumes and networks with a Compose project label whose project has no container stay
  unattached (listed on the node page).
- "Contains a database" is detected again (:mod:`ferryway_central.stacks.database`).
- Definition reads are requested for stacks that are new, whose ``(service, config_hash)``
  pairs (Compose) or container ``(ID, name)`` (standalone) changed since the last read, or
  whose last read is older than :data:`READ_EVERY`. After :data:`MAX_FAILED_READS` reads in a
  row that did not succeed for the same signature, the next one waits until the signature
  changes or :data:`READ_EVERY` has passed since the last attempt.
- An inventory taken before the stored one, arriving within :data:`STALE_WINDOW` of it (two
  inventories of one node completing out of order), is not applied.
"""

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import (
    Component,
    ComponentKind,
    LockedReason,
    NodeInventory,
    Stack,
    StackKind,
    StackStatus,
)
from ferryway_central.db.models_restore import StackKeyClaim, remnant_runs
from ferryway_central.inventory import system_paths
from ferryway_central.inventory.assembly import Assembled
from ferryway_central.nodes import commands
from ferryway_central.schedule.members import join as join_schedules
from ferryway_central.stacks import database

log = logging.getLogger(__name__)

READ_EVERY = timedelta(hours=24)
MAX_FAILED_READS = 3
STALE_WINDOW = timedelta(minutes=5)
MAX_KEY = 1024
MAX_STACK_KEY = 512
MAX_STACK_NAME = 255
MAX_DOCKER_ID = 128
MAX_COUNT = 1_000_000
NETWORK_VOLUME_KINDS = frozenset({"nfs", "cifs", "plugin"})


@dataclass(frozen=True)
class ReadRequest:
    """A definition read to request after the transaction commits."""

    stack_id: UUID
    stack_key: str
    signature: str


@dataclass
class ApplyResult:
    reads: list[ReadRequest]
    stacks_seen: int
    stacks_missing: int
    skipped: list[str]
    stale: bool = False
    """True when the inventory was older than the stored one and not applied."""
    remnants_running: list[UUID] = field(default_factory=list)
    """Stage 10: open remnant claims of this node whose key has a running container or a
    restart policy other than "no" (the restore stops them again, design point 31)."""


def _clean_key(text: str) -> str | None:
    if not text or len(text.encode("utf-8")) > MAX_KEY:
        return None
    return text


def signature(kind: str, containers: list[dict[str, Any]]) -> str:
    """What a definition read depends on: sorted ``(service, config_hash)`` pairs of the
    project's containers, one per container (one-off ones excluded), so scaling a service
    changes it too; or the standalone container's ``(ID, name)`` (a rename changes the saved
    description)."""
    if kind == StackKind.CONTAINER.value:
        parts: list[Any] = sorted((c.get("id", ""), c.get("name", "")) for c in containers)
    else:
        parts = sorted(
            (
                (c.get("compose") or {}).get("service", ""),
                (c.get("compose") or {}).get("config_hash", ""),
            )
            for c in containers
            if not (c.get("compose") or {}).get("oneoff")
        )
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _docker_id(value: Any) -> str | None:
    """A Docker object ID as stored (None when empty or implausibly long)."""
    if not isinstance(value, str) or not value or len(value) > MAX_DOCKER_ID:
        return None
    return value


def _container_summary(c: dict[str, Any]) -> dict[str, Any]:
    compose = c.get("compose")
    return {
        "image_ref": c.get("image_ref", ""),
        "image_id": c.get("image_id", ""),
        "state": c.get("state", ""),
        "health": c.get("health", ""),
        "restart_policy": c.get("restart_policy", ""),
        "restart_max_retries": c.get("restart_max_retries", 0),
        "created_unix_ms": int(c.get("created_unix_ms") or 0),
        "compose": compose,
        "networks": c.get("networks", []),
        "network_mode": c.get("network_mode", ""),
        "ports": c.get("ports", []),
    }


@dataclass
class _Wanted:
    docker_id: str | None
    summary: dict[str, Any]
    locked: str | None


def _components(
    stack: dict[str, Any],
    volumes: dict[str, dict[str, Any]],
    networks: dict[str, dict[str, Any]],
    images: dict[str, dict[str, Any]],
    docker_root: str | None,
) -> dict[tuple[str, str], _Wanted]:
    wanted: dict[tuple[str, str], _Wanted] = {}
    for c in stack.get("containers", []):
        name = _clean_key(c.get("name", ""))
        if name is None:
            continue
        wanted[(ComponentKind.CONTAINER.value, name)] = _Wanted(
            _docker_id(c.get("id")), _container_summary(c), None
        )
        for mount in c.get("mounts", []):
            mtype = mount.get("type")
            source = mount.get("source", "")
            if mtype == "bind":
                if not source.startswith("/"):
                    continue
                path = _clean_key(system_paths.clean(source))
                if path is None:
                    continue
                reason = system_paths.system_reason(path, docker_root)
                if mount.get("system_path") and reason is None:
                    reason = mount.get("system_reason") or path
                entry = wanted.setdefault(
                    (ComponentKind.BIND.value, path),
                    _Wanted(
                        None,
                        {"source": path, "destinations": [], "containers": [], "read_only": True},
                        LockedReason.SYSTEM_PATH.value if reason else None,
                    ),
                )
                if reason:
                    entry.summary["system_reason"] = reason
            elif mtype == "volume":
                vname = _clean_key(source)
                if vname is None:
                    continue
                info = volumes.get(vname, {})
                locked = None
                device = info.get("bind_device") or ""
                device_reason = (
                    system_paths.system_reason(device, docker_root)
                    if info.get("kind") == "bind_backed" and device.startswith("/")
                    else None
                )
                if info.get("kind") in NETWORK_VOLUME_KINDS:
                    locked = LockedReason.NETWORK_VOLUME.value
                elif vname == commands.STATE_VOLUME:
                    locked = LockedReason.FERRYWAY.value
                elif device_reason is not None:
                    # A volume over a system directory would copy it like a bind would.
                    locked = LockedReason.SYSTEM_PATH.value
                entry = wanted.setdefault(
                    (ComponentKind.VOLUME.value, vname),
                    _Wanted(
                        None,
                        {
                            "name": vname,
                            "driver": info.get("driver", ""),
                            "scope": info.get("scope", ""),
                            "kind": info.get("kind", "unspecified"),
                            "anonymous": bool(info.get("anonymous")),
                            "compose_project": info.get("compose_project", ""),
                            "compose_volume": info.get("compose_volume", ""),
                            "bind_device": info.get("bind_device", ""),
                            "destinations": [],
                            "containers": [],
                            "read_only": True,
                        },
                        locked,
                    ),
                )
                if device_reason is not None:
                    entry.summary["system_reason"] = device_reason
            else:
                continue
            summary = entry.summary
            dest = mount.get("destination", "")
            if dest and dest not in summary["destinations"]:
                summary["destinations"].append(dest)
            if name not in summary["containers"]:
                summary["containers"].append(name)
            summary["read_only"] = summary["read_only"] and bool(mount.get("read_only"))
            if mtype == "bind" and mount.get("propagation"):
                summary["propagation"] = mount["propagation"]
        for net in c.get("networks", []):
            nname = _clean_key(net)
            if nname is None:
                continue
            info = networks.get(nname, {})
            wanted.setdefault(
                (ComponentKind.NETWORK.value, nname),
                _Wanted(
                    _docker_id(info.get("id")),
                    {
                        key: info[key]
                        for key in (
                            "driver",
                            "scope",
                            "internal",
                            "attachable",
                            "enable_ipv6",
                            "compose_project",
                            "compose_network",
                            "ipam",
                            "parent",
                        )
                        if key in info
                    },
                    None,
                ),
            )
        ref = _clean_key(c.get("image_ref", "") or c.get("image_id", ""))
        if ref is not None:
            image_id = c.get("image_id", "")
            info = images.get(image_id, {})
            wanted.setdefault(
                (ComponentKind.IMAGE.value, ref),
                _Wanted(
                    _docker_id(image_id),
                    {
                        "image_id": image_id,
                        "repo_tags": info.get("repo_tags", []),
                        "repo_digests": info.get("repo_digests", []),
                        "origin": info.get("origin", "unspecified"),
                        "created_unix_ms": int(info.get("created_unix_ms") or 0),
                        "size_bytes": int(info.get("size_bytes") or 0),
                    },
                    None,
                ),
            )
    return wanted


def _expected_key(stack: dict[str, Any]) -> tuple[str, str] | None:
    kind = stack.get("kind")
    name = stack.get("name", "")
    if not name:
        return None
    if kind == "compose_project":
        return f"compose:{name}", StackKind.COMPOSE.value
    if kind == "single_container":
        return f"container:{name}", StackKind.CONTAINER.value
    return None


def _unattached(inv: Assembled, projects: set[str]) -> dict[str, list[str]]:
    volumes = sorted(
        v["name"]
        for v in inv.volumes
        if v.get("compose_project") and v["compose_project"] not in projects
    )
    networks = sorted(
        n["name"]
        for n in inv.networks
        if n.get("compose_project") and n["compose_project"] not in projects
    )
    return {"volumes": volumes[:500], "networks": networks[:500]}


async def apply(
    db: AsyncSession,
    inv: Assembled,
    now: datetime,
    *,
    extra_database_images: list[str] | None = None,
) -> ApplyResult:
    """Update the catalogue of ``inv.node_id`` (flushes; the caller commits)."""
    node_id = inv.node_id
    volumes = {v["name"]: v for v in inv.volumes if v.get("name")}
    networks = {n["name"]: n for n in inv.networks if n.get("name")}
    images = {i["id"]: i for i in inv.images if i.get("id")}
    docker_root = inv.host.get("docker_root_dir") or None

    row = await db.scalar(select(NodeInventory).where(NodeInventory.node_id == node_id))
    if (
        row is not None
        and row.taken_at is not None
        and inv.taken_at is not None
        and inv.taken_at < row.taken_at
        and now - row.received_at < STALE_WINDOW
    ):
        log.info("inventory of node %s is older than the stored one: not applied", node_id)
        return ApplyResult([], 0, 0, [], stale=True)

    stacks = list(
        await db.scalars(select(Stack).where(Stack.node_id == node_id, Stack.deleted_at.is_(None)))
    )
    by_key = {s.key: s for s in stacks}
    components: dict[UUID, list[Component]] = {s.id: [] for s in stacks}
    if stacks:
        for comp in await db.scalars(
            select(Component).where(Component.stack_id.in_([s.id for s in stacks]))
        ):
            components.setdefault(comp.stack_id, []).append(comp)
    claimed = await _claim_standalone(db, inv, stacks, components, by_key)
    # Stage 10: keys claimed by a restore (reserved for the stack being recreated here, or
    # left here by a stack that moved) never become a Stack of this node.
    claims = {
        c.key: c
        for c in await db.scalars(
            select(StackKeyClaim).where(
                StackKeyClaim.node_id == node_id, StackKeyClaim.closed_at.is_(None)
            )
        )
    }
    remnants_running: list[UUID] = []

    seen: set[UUID] = set()
    seen_claims: set[str] = set()
    reads: list[ReadRequest] = []
    present: list[Stack] = []
    skipped: list[str] = []
    projects: set[str] = set()
    for item in inv.stacks:
        expected = _expected_key(item)
        if (
            expected is None
            or item.get("key") != expected[0]
            or len(expected[0].encode("utf-8")) > MAX_STACK_KEY
            or len(item["name"]) > MAX_STACK_NAME
        ):
            skipped.append("invalid_stack_key")
            continue
        key, kind = expected
        if kind == StackKind.COMPOSE.value:
            projects.add(item["name"])
            stack = by_key.get(key)
        else:
            stack = claimed.get(key)
        if stack is not None and stack.id in seen:
            skipped.append("duplicate_stack_key")
            continue
        containers = item.get("containers", [])
        is_new = False
        claim = claims.get(key)
        if stack is None and claim is not None:
            claim.detail = {
                "containers": [
                    {
                        "name": str(c.get("name", ""))[:255],
                        "state": str(c.get("state", ""))[:32],
                        "restart_policy": str(c.get("restart_policy", ""))[:32],
                    }
                    for c in containers[:100]
                ],
                "volumes": sorted(
                    {
                        str(mt.get("source", ""))[:255]
                        for c in containers
                        for mt in c.get("mounts") or []
                        if mt.get("type") == "volume"
                    }
                )[:100],
                "seen_at": now.isoformat(),
            }
            if claim.kind == "remnant" and remnant_runs(containers):
                remnants_running.append(claim.id)
            seen_claims.add(key)
            continue
        if stack is None:
            stack = Stack(
                node_id=node_id,
                key=key,
                kind=kind,
                name=item["name"][:255],
                status=StackStatus.PRESENT.value,
                first_seen_at=now,
                last_seen_at=now,
                has_database_detected=True,
                max_downtime_minutes=30,
                health_timeout_minutes=5,
                created_at=now,
            )
            db.add(stack)
            await db.flush()  # components reference it (no ORM relationship orders inserts)
            by_key[key] = stack
            components[stack.id] = []
            is_new = True
        seen.add(stack.id)
        present.append(stack)
        stack.name = item["name"][:255]
        stack.status = StackStatus.PRESENT.value
        stack.last_seen_at = now
        if kind == StackKind.CONTAINER.value:
            stack.kind = kind
        elif stack.kind == StackKind.CONTAINER.value:
            stack.kind = StackKind.COMPOSE.value
        stack.has_database_detected = database.detect(
            (
                database.ContainerFacts(
                    c.get("image_ref", "") or c.get("image_id", ""),
                    (c.get("compose") or {}).get("service", ""),
                )
                for c in containers
            ),
            extra_database_images or (),
        )
        wanted = _components(item, volumes, networks, images, docker_root)
        existing = {(c.kind, c.key): c for c in components[stack.id]}
        for (ckind, ckey), want in wanted.items():
            found = existing.get((ckind, ckey))
            if found is not None:
                comp = found
            else:
                comp = Component(
                    stack_id=stack.id,
                    kind=ckind,
                    key=ckey,
                    first_seen_at=now,
                    created_at=now,
                )
                db.add(comp)
                components[stack.id].append(comp)
            comp.docker_id = want.docker_id
            comp.summary = want.summary
            comp.present = True
            comp.last_seen_at = now
            comp.locked_reason = want.locked
        for (ckind, ckey), comp in existing.items():
            if (ckind, ckey) not in wanted:
                comp.present = False
        sig = signature(kind, containers)
        stale = stack.definition_read_at is None or now - stack.definition_read_at >= READ_EVERY
        if (is_new or sig != stack.definition_signature or stale) and not _backing_off(
            stack, sig, now
        ):
            reads.append(ReadRequest(stack.id, key, sig))

    for key, claim in claims.items():
        if key not in seen_claims and claim.kind == "remnant":
            # The key is gone from the node: the remnant was removed by hand.
            claim.closed_at, claim.closed_reason = now, "gone"

    missing = 0
    for stack in stacks:
        if stack.id in seen:
            continue
        if stack.status != StackStatus.MISSING.value:
            stack.status = StackStatus.MISSING.value
        missing += 1
        for comp in components.get(stack.id, []):
            comp.present = False

    content = {
        "host": inv.host,
        "stacks": inv.stacks,
        "volumes": inv.volumes,
        "networks": inv.networks,
        "images": inv.images,
        "warnings": inv.warnings,
        "excluded_ferryway_containers": min(inv.excluded_ferryway_containers, MAX_COUNT),
        "unattached": _unattached(inv, projects),
    }
    await db.flush()
    await join_schedules(db, node_id, present, now)
    if row is None:
        row = NodeInventory(node_id=node_id, created_at=now)
        db.add(row)
    row.inventory_id = inv.inventory_id
    row.taken_at = inv.taken_at
    row.received_at = now
    row.content = content
    row.docker_root_dir = (inv.host.get("docker_root_dir") or None) and inv.host["docker_root_dir"][
        :1024
    ]
    row.image_store = (inv.host.get("image_store") or "")[:64] or None
    row.api_version = (inv.host.get("api_version") or "")[:16] or None
    row.excluded_ferryway_containers = min(inv.excluded_ferryway_containers, MAX_COUNT)
    await db.flush()
    if skipped:
        log.warning(
            "inventory of node %s: %d stacks skipped (%s)",
            node_id,
            len(skipped),
            ", ".join(sorted(set(skipped))),
        )
    return ApplyResult(reads, len(seen), missing, skipped, remnants_running=remnants_running)


async def current_signature(db: AsyncSession, stack: Stack) -> str:
    """:func:`signature` of the stack's present containers as last inventoried (a read the
    user asks for records it, so the next inventory does not read again)."""
    containers = [
        {"id": c.docker_id or "", "name": c.key, "compose": (c.summary or {}).get("compose")}
        for c in await db.scalars(
            select(Component).where(
                Component.stack_id == stack.id,
                Component.kind == ComponentKind.CONTAINER.value,
                Component.present.is_(True),
            )
        )
    ]
    kind = StackKind.CONTAINER.value if stack.kind == StackKind.CONTAINER.value else "compose"
    return signature(kind, containers)


def _backing_off(stack: Stack, sig: str, now: datetime) -> bool:
    """True after :data:`MAX_FAILED_READS` unsuccessful reads in a row for this signature,
    until :data:`READ_EVERY` has passed since the last attempt."""
    return (
        stack.definition_failed_reads >= MAX_FAILED_READS
        and stack.definition_attempt_signature == sig
        and stack.definition_attempt_at is not None
        and now - stack.definition_attempt_at < READ_EVERY
    )


async def _claim_standalone(
    db: AsyncSession,
    inv: Assembled,
    stacks: list[Stack],
    components: dict[UUID, list[Component]],
    by_key: dict[str, Stack],
) -> dict[str, Stack]:
    """Stack of each standalone container of the inventory, by key: the stack that owned the
    container's ID, else the stack with the container's name. Stacks whose key changes are
    re-keyed in two steps (a temporary key first), so swaps and chains never break the
    ``(node, key)`` uniqueness; a stack not in the inventory that holds a key now taken is
    re-keyed ``<key>@<12 hex of its last container ID>`` (or of its id)."""
    owner: dict[str, Stack] = {}
    for s in stacks:
        if s.kind != StackKind.CONTAINER.value:
            continue
        for comp in components.get(s.id, []):
            if comp.kind == ComponentKind.CONTAINER.value and comp.docker_id:
                owner[comp.docker_id] = s
    items: list[tuple[str, list[str]]] = []
    for item in inv.stacks:
        expected = _expected_key(item)
        if expected is None or expected[1] != StackKind.CONTAINER.value:
            continue
        if item.get("key") != expected[0]:
            continue
        ids = [str(c.get("id", "")) for c in item.get("containers", []) if c.get("id")]
        items.append((expected[0], ids))
    claimed: dict[str, Stack] = {}
    taken: set[UUID] = set()
    for key, ids in items:  # by container ID first
        for cid in ids:
            found = owner.get(cid)
            if found is not None and found.id not in taken and key not in claimed:
                claimed[key] = found
                taken.add(found.id)
    for key, _ids in items:  # then by name, unless that stack's container is elsewhere
        found = by_key.get(key)
        if key not in claimed and found is not None and found.id not in taken:
            claimed[key] = found
            taken.add(found.id)
    moving = [(key, st) for key, st in claimed.items() if st.key != key]
    if not moving:
        return claimed
    wanted = {key for key, _ in moving}
    blockers = [
        st for st in stacks if st.key in wanted and st.id not in taken and st.deleted_at is None
    ]
    for st in [s for _, s in moving] + blockers:
        by_key.pop(st.key, None)
        st.key = f"~rekey:{st.id.hex}"
    await db.flush()
    for st in blockers:
        last = next(
            (
                c.docker_id
                for c in components.get(st.id, [])
                if c.kind == ComponentKind.CONTAINER.value and c.docker_id
            ),
            st.id.hex,
        )
        base = st.name if st.name else "container"
        st.key = f"container:{base}@{last[:12]}"[:MAX_STACK_KEY]
        by_key[st.key] = st
    for key, st in moving:
        st.key = key
        by_key[key] = st
    await db.flush()
    return claimed


def working_dir(components: list[Component]) -> str:
    """``working_dir`` label of the most recently created container (one-off ones excluded)."""
    best: tuple[int, str] = (-1, "")
    for comp in components:
        if comp.kind != ComponentKind.CONTAINER.value or not comp.present:
            continue
        summary = comp.summary or {}
        compose = summary.get("compose") or {}
        if compose.get("oneoff"):
            continue
        created = int(summary.get("created_unix_ms") or 0)
        if created > best[0]:
            best = (created, compose.get("working_dir", ""))
    return best[1]
