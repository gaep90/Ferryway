"""Checks of a migration (phase A and ``switch_checking``): the agents report facts, this module
turns them into rows with a level (P4, P10, P32). Pure functions, no database.

A row is ``{check, outcome, level, params, changed}``; its id is ``<check>.<outcome>``, one row
per (check, outcome), every subject listed in ``params.items``. ``params`` holds names, paths,
ports, sizes, interface names and dates only. Red blocks, yellow must be accepted (its id in
``choices.accepted``), green informs. Text key: ``migration.checks.<check>.<outcome>``.
"""

from collections.abc import Iterable
from typing import Any

from ferryway_central.migration import model as m
from ferryway_central.migration import specs

RED, YELLOW, GREEN = "red", "yellow", "green"

ROW_LIMIT = 200
"""Most subjects listed in one row (the rest is counted in ``params.more``)."""


def row_id(row: dict[str, Any]) -> str:
    return f"{row['check']}.{row['outcome']}"


class Rows:
    """Collects rows; a second subject of the same (check, outcome) joins its row."""

    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}

    def add(self, check: str, outcome: str, level: str, item: Any = None, **params: Any) -> None:
        key = f"{check}.{outcome}"
        row = self._rows.get(key)
        if row is None:
            row = {
                "check": check,
                "outcome": outcome,
                "level": level,
                "params": {},
                "changed": False,
            }
            self._rows[key] = row
        p = row["params"]
        if item is not None:
            items = p.setdefault("items", [])
            if item not in items:
                if len(items) < ROW_LIMIT:
                    items.append(item)
                else:
                    p["more"] = int(p.get("more") or 0) + 1
        for k, v in params.items():
            p[k] = v

    def list(self) -> list[dict[str, Any]]:
        order = {RED: 0, YELLOW: 1, GREEN: 2}
        return sorted(
            self._rows.values(), key=lambda r: (order[r["level"]], r["check"], r["outcome"])
        )


def entries(value: Any) -> dict[str, str]:
    """A protobuf map as :func:`~ferryway_central.inventory.plain.plain` gives it (a list of
    ``{key, value}``), or a dict, as a dict."""
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    out: dict[str, str] = {}
    for e in value or []:
        if isinstance(e, dict) and "key" in e:
            out[str(e["key"])] = str(e.get("value") or "")
    return out


def need_with_margin(need: int) -> int:
    """P7: need + 10 % + 1 GiB."""
    return int(need + need * m.SPACE_MARGIN_RATIO + m.SPACE_MARGIN_MIN)


def _port(p: dict[str, Any] | None) -> dict[str, Any]:
    """A published port as a row subject: ``{port, protocol}`` (the web contract), plus
    ``host_ip`` when the port is bound to one address."""
    p = p or {}
    out: dict[str, Any] = {
        "port": int(p.get("host_port") or 0),
        "protocol": str(p.get("protocol") or "tcp"),
    }
    if p.get("host_ip"):
        out["host_ip"] = str(p["host_ip"])
    return out


COPIED = ("copy", "tag_moved", "tag_exists")
"""Image outcomes the pre-copy copies."""


def images_to_copy(
    source: dict[str, Any] | None,
    arrival: dict[str, Any] | None,
    own: dict[str, dict[str, str]] | None = None,
    *,
    from_registry: bool = False,
) -> list[str]:
    """References the pre-copy copies (:data:`COPIED`)."""
    found = image_outcomes(source, arrival, own, from_registry=from_registry)
    return sorted(r for r, o in found.items() if o in COPIED)


def _digests(image: dict[str, Any], name: str) -> set[str]:
    return {str(d).rpartition("@")[2] for d in image.get(name) or []}


def image_outcomes(
    source: dict[str, Any] | None,
    arrival: dict[str, Any] | None,
    own: dict[str, dict[str, str]] | None = None,
    *,
    from_registry: bool = False,
) -> dict[str, str]:
    """Outcome of each image reference of the stack (owner questions 28, 29, 33). ``own``: the
    images this migration loaded (``plan.own_images``). A tag that names the old node's image
    on the new one too, or the copy loaded from it, has nothing left to do: ``present``.

    A migration takes the old node's images with it, whatever the registry has (owner, 31 Dec);
    ``from_registry``: those the new node can download are downloaded, as chosen."""
    facts = {str(i.get("reference")): i for i in (source or {}).get("images") or []}
    states = {str(i.get("reference")): i for i in (arrival or {}).get("images") or []}
    out: dict[str, str] = {}
    for ref in sorted(set(facts) | set(states)):
        fact = facts.get(ref)
        state = states.get(ref) or {}
        if fact is not None and not fact.get("matches_containers", True):
            out[ref] = "changed_locally"
            continue
        if "@" in ref:
            # By digest: one content only, so an image already there is the right one, and an
            # archive of it carries no name to create the stack from: never copied.
            if state.get("present"):
                out[ref] = "present"
            elif state.get("availability") == "pullable":
                out[ref] = "pullable"
            else:
                out[ref] = "digest_unavailable"
            continue
        availability = str(state.get("availability") or "unspecified")
        used_by = list(state.get("used_by") or [])
        present = bool(state.get("present"))
        wanted = str((fact or {}).get("image_id") or "")
        there = str(state.get("present_image_id") or "")
        loaded = (own or {}).get(ref) or {}
        if present and wanted and there:
            copied = loaded.get("source_image_id") == wanted and loaded.get("image_id") == there
            if there == wanted or copied:
                out[ref] = "present"
                continue
        if fact is not None and not from_registry:
            # The same image has another id in another image store, but the same digest.
            theirs = _digests(state, "present_repo_digests")
            if present and theirs & _digests(fact, "repo_digests"):
                out[ref] = "present"
            elif present:
                out[ref] = "tag_in_use" if used_by else "tag_exists"
            else:
                out[ref] = "copy"
            continue
        if availability == "pullable":
            digests = [str(d) for d in (fact or {}).get("repo_digests") or []]
            registry = str(state.get("registry_digest") or "")
            moved = bool(digests and registry and not any(d.endswith(registry) for d in digests))
            if moved and fact is not None:
                out[ref] = "tag_in_use" if present and used_by else "tag_moved"
            else:
                out[ref] = "present" if present else "pullable"
            continue
        if fact is None:
            out[ref] = "present" if present else "unavailable"
            continue
        if present and used_by:
            out[ref] = "tag_in_use"
        elif present:
            out[ref] = "tag_exists"
        else:
            out[ref] = "copy"
    return out


def still_to_write(fs: dict[str, Any], f: dict[str, Any], outcomes: dict[str, str]) -> int:
    """The need of one file system without what is not going to be written: the images that are
    not copied, and what this migration (or an attempt it repeats) already put in a volume or
    folder that is still filled."""
    need = int(fs.get("need_bytes") or 0)
    listed = {str(i) for i in fs.get("items") or []}
    for image in (f.get("source") or {}).get("images") or []:
        ref = str(image.get("reference"))
        if f"image:{ref}" in listed and outcomes.get(ref) not in COPIED:
            need -= 2 * int(image.get("size_bytes") or 0)
    arrival = f.get("arrival") or {}
    filled = {
        *(
            ("volume", str(n.get("name")))
            for n in arrival.get("names") or []
            if n.get("status") in ("volume_own", "volume_not_empty")
        ),
        *(
            ("bind", str(p.get("path")))
            for p in arrival.get("paths") or []
            if p.get("status") == "own"
        ),
    }
    written = f.get("written") or {}
    for it in f.get("items") or []:
        key = (str(it.get("kind")), str(it.get("target")))
        if f"{key[0]}:{key[1]}" in listed and key in filled:
            need -= min(int(it.get("size") or 0), int(written.get(key) or 0))
    return max(0, need)


def build(f: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows of one evaluation. ``f`` (facts), every key optional:

    - ``admin`` (bool), ``held`` (recovery hold), ``nodes`` (red outcomes), ``agent_too_old``
      (node names), ``busy`` (red outcomes), ``backup_waiting`` (bool), ``running`` (bool);
    - ``repository``: ``ready``, ``check_failed``, ``missing``, ``password_mismatch``,
      ``unreachable`` or ``none``;
    - ``copy``: ``{outcome: recent|hot|database_old|database_none, date}``,
      ``not_in_copy`` (item names);
    - ``items`` (``[{kind, source, excluded}]``); ``items_added`` (names the pre-copy did not
      prepare: the switch waits for a new one);
    - ``source`` / ``arrival``: the plain ``migration.source.check`` / ``migration.check``
      results (None while not run, ``{"failure": code}`` when the check failed);
    - ``choices`` (``{macvlan_parents}``); ``own_ids`` and ``retry_ids`` (migration ids);
      ``own_paths`` / ``own_volumes`` and ``retry_paths`` / ``retry_volumes`` (folders and
      volumes filled by this migration / by the attempts it repeats: a volume that was there
      before has no label to tell it); ``retry_at`` (date of the last of them);
    - ``own_networks`` (made by this migration);
    - ``written`` (``{(kind, name): bytes}`` of those volumes and folders) and ``own_images``
      (``plan.own_images``);
    - ``names_taken`` (claims of other stacks, Portainer stack names: names);
    - ``route``, ``route_reason``, ``drift`` (bool), ``stack_check`` (failure code or None);
    - ``arrival_docker`` (the arrival node is in no Portainer), ``old_in_portainer`` (the old
      stack is a Portainer stack), ``portainer_changed`` (Portainer has it on another
      environment or under another name), ``lost`` (``routes.lost``);
    - ``platforms`` (origin, arrival); ``system_binds`` (paths on the system list);
      ``file_binds`` (bind sources that are a single file).
    """
    rows = Rows()
    if f.get("admin") is False:
        rows.add("role", "not_admin", RED)
    if f.get("held"):
        rows.add("recovery_hold", "held", RED)
    for outcome, name in f.get("nodes") or []:
        rows.add("nodes", outcome, RED, name)
    for name in f.get("agent_too_old") or []:
        rows.add("agent", "too_old", RED, name)
    for outcome in f.get("busy") or []:
        rows.add("stack_busy", outcome, RED)
    if f.get("backup_waiting"):
        rows.add("stack_busy", "backup_waiting", YELLOW)
    if f.get("running") is False:
        rows.add("stack_running", "not_running", YELLOW)
    repo = f.get("repository")
    if repo in ("missing", "password_mismatch", "unreachable", "none"):
        rows.add("repository", repo, RED)
    elif repo == "check_failed":
        rows.add("repository", "check_failed", YELLOW)
    copy = f.get("copy") or {}
    if copy.get("outcome") in ("recent", "hot"):
        rows.add("copy_source", copy["outcome"], GREEN, date=copy.get("date"))
    elif copy.get("outcome") in ("database_old", "database_none"):
        rows.add("copy_source", copy["outcome"], YELLOW, date=copy.get("date"))
    item_sizes = {str(i.get("source")): i.get("size") for i in f.get("items") or []}
    for name in f.get("not_in_copy") or []:
        missing: dict[str, Any] = {"name": name}
        if item_sizes.get(name) is not None:
            missing["size"] = int(item_sizes[name] or 0)
        rows.add("copy_source", "items_not_in_copy", YELLOW, missing)
    items = f.get("items")
    if items is not None:
        if not items and not f.get("has_definition", True):
            rows.add("items", "nothing", RED)
        for it in items:
            if it.get("excluded"):
                rows.add("items", "excluded_copied", GREEN, it.get("source"))
    for name in f.get("items_added") or []:
        rows.add("items", "changed", YELLOW, name)
    _agent_rows(rows, f)
    route = f.get("route")
    if f.get("portainer_changed"):
        rows.add("recreate", "portainer_changed", RED)
    if route in ("agent_compose", "agent_description"):
        if f.get("old_in_portainer"):
            for what in f.get("lost") or [None]:
                rows.add("recreate", "leaves_portainer", YELLOW, what)
        if f.get("arrival_docker"):
            rows.add("recreate", "agent", GREEN)
        else:
            rows.add("recreate", "agent_route", YELLOW, reason=f.get("route_reason") or route)
        if route == "agent_description":
            rows.add("recreate", "definition_docker", YELLOW)
    elif route == "portainer" and f.get("old_in_portainer"):
        for what in f.get("lost") or [None]:
            rows.add("recreate", "portainer_new_stack", YELLOW, what)
    elif route == "portainer_move":
        rows.add("recreate", "portainer_move", GREEN)
    if route == "portainer" and f.get("route_reason") == "insists_on_download":
        rows.add("recreate", "pull_policy", YELLOW)
    for what in f.get("lost") or []:
        if what in ("webhook", "updates"):
            rows.add("recreate", "updates_suspended", GREEN, what)
    if f.get("drift"):
        rows.add("recreate", "definition_drift", YELLOW)
    if f.get("stack_check") in ("unsafe_setting", "stack_exists"):
        rows.add("recreate", str(f["stack_check"]), RED)
    return rows.list()


def _agent_rows(rows: Rows, f: dict[str, Any]) -> None:
    source = f.get("source")
    arrival = f.get("arrival")
    if source is not None and source.get("failure") not in (None, "none", "unspecified"):
        rows.add("nodes", "unreachable", RED, "origin", failure=str(source.get("failure")))
        source = None
    if arrival is not None and arrival.get("failure") not in (None, "none", "unspecified"):
        rows.add("nodes", "unreachable", RED, "arrival", failure=str(arrival.get("failure")))
        arrival = None
    platforms = f.get("platforms") or (None, None)
    a_plat = (source or {}).get("platform") or platforms[0]
    b_plat = (arrival or {}).get("platform") or platforms[1]
    if a_plat and b_plat and str(a_plat) != str(b_plat):
        rows.add("architecture", "different", RED, from_arch=str(a_plat), to_arch=str(b_plat))
    if source is not None and source.get("host_network_containers"):
        for name in source["host_network_containers"]:
            rows.add("ports", "undeclared", YELLOW, str(name))
    if arrival is None:
        return
    # Ports (proof M3).
    taken = {"listener", "container_running", "container_restarts"}
    any_port = False
    for p in arrival.get("ports") or []:
        any_port = True
        holder = str(p.get("holder") or "unspecified")
        subject: dict[str, Any] = {**_port(p.get("port")), "holder": holder}
        if p.get("container"):
            subject["container"] = str(p["container"])
        if holder in taken:
            rows.add("ports", "taken", RED, subject)
        elif holder == "address_missing":
            rows.add("ports", "address_missing", RED, subject)
        elif holder == "container_stopped":
            rows.add("ports", "stopped_container", YELLOW, subject)
        elif holder in ("not_available", "unspecified"):
            rows.add("ports", "not_available", YELLOW, subject)
    if any_port and not any(r["check"] == "ports" and r["level"] != GREEN for r in rows.list()):
        rows.add("ports", "free", GREEN)
    # Networks and macvlan (proof M2).
    choices = f.get("choices") or {}
    parents = choices.get("macvlan_parents") or {}
    interfaces = [str(i) for i in arrival.get("interfaces") or []]
    fixed: dict[str, list[str]] = {}
    for a in (source or {}).get("fixed_addresses") or []:
        ips = fixed.setdefault(str(a.get("network")), [])
        if a.get("ipv4"):
            ips.append(str(a["ipv4"]))
    moved = specs.moved_subnets(f)
    chosen = {
        str((n.get("spec") or {}).get("name"))
        for n in (source or {}).get("networks") or []
        if n.get("docker_subnet")
    }
    for n in arrival.get("networks") or []:
        name = str(n.get("name"))
        status = str(n.get("status") or "unspecified")
        if status == "conflict" and n.get("differences") == ["ipam"] and name in chosen:
            # Only the subnet differs, and Docker had chosen it: the network does. One this
            # migration made was accepted then (``new_subnet``).
            if name in (f.get("own_networks") or []):
                rows.add("networks", "same", GREEN, name)
            else:
                rows.add("networks", "other_subnet", YELLOW, name)
        elif name in moved:
            rows.add(
                "networks", "new_subnet", YELLOW, {"network": name, "with": n.get("overlaps_with")}
            )
        elif status == "conflict":
            rows.add(
                "networks",
                "conflict",
                RED,
                {"network": name, "settings": n.get("differences") or []},
            )
        elif status == "subnet_overlap":
            rows.add(
                "networks", "subnet_overlap", RED, {"network": name, "with": n.get("overlaps_with")}
            )
        elif status == "labels_differ":
            rows.add("networks", "labels_differ", YELLOW, name)
        elif status == "same":
            rows.add("networks", "same", GREEN, name)
        elif status == "absent":
            rows.add("networks", "create", GREEN, name)
        parent_status = str(n.get("parent_status") or "not_applicable")
        parent = str(n.get("parent") or "")
        if parent_status == "missing":
            if not interfaces:
                rows.add("macvlan", "no_candidate", RED, {"network": name, "parent": parent})
            else:
                rows.add(
                    "macvlan",
                    "parent_missing",
                    RED,
                    {"network": name, "parent": parent, "candidates": interfaces},
                )
        elif parent_status == "busy":
            rows.add("macvlan", "parent_busy", RED, {"network": name, "parent": parent})
        elif parent_status == "shared_idle":
            rows.add("macvlan", "parent_shared_idle", YELLOW, {"network": name, "parent": parent})
        elif parent_status == "vlan_created":
            rows.add("macvlan", "vlan_created", GREEN, {"network": name, "parent": parent})
        elif parent_status == "present":
            outcome = "chosen" if parents.get(name) else "same"
            rows.add("macvlan", outcome, GREEN, {"network": name, "parent": parent})
        if parent_status != "not_applicable" and name in fixed:
            if n.get("addresses_probeable", True):
                # The addresses the switch probes before it creates the stack.
                kept = {"network": name, "ips": sorted(set(fixed[name]))}
                rows.add("macvlan", "addresses_kept", GREEN, kept)
            else:
                rows.add("macvlan", "not_probeable", YELLOW, name)
    # Images (proof M6).
    sizes = {
        str(i.get("reference")): int(i.get("size_bytes") or 0)
        for i in (source or {}).get("images") or []
    }
    # "used by": the stack's containers that run each image (shown with the image list).
    users = {
        str(i.get("reference")): sorted(str(c) for c in i.get("containers") or [])
        for i in (source or {}).get("images") or []
    }
    from_registry = (f.get("choices") or {}).get("images_from") == "registry"
    outcomes = image_outcomes(source, arrival, f.get("own_images"), from_registry=from_registry)
    for ref, outcome in outcomes.items():
        level = {
            "unavailable": RED,
            "digest_unavailable": RED,
            "changed_locally": RED,
            "tag_in_use": RED,
            "copy": YELLOW if from_registry else GREEN,
            "tag_moved": YELLOW,
            "tag_exists": YELLOW,
        }.get(outcome, GREEN)
        image: Any = (
            {"reference": ref, "size": sizes[ref], "services": users.get(ref, [])}
            if outcome == "copy" and ref in sizes
            else ref
        )
        rows.add("images", outcome, level, image)
    # Disk space (P7).
    # The row texts read ``free``, ``need`` and ``margin`` (bytes) from the row's params and
    # the subjects from ``items``; with several file systems the last one's sizes are shown.
    # An item whose size could not be read counts as nothing there: never "enough".
    unread = {
        f"{it.get('kind')}:{it.get('target')}"
        for it in f.get("items") or []
        if it.get("size") is None
    }
    for fs in arrival.get("filesystems") or []:
        need = still_to_write(fs, f, outcomes)
        names = [str(i) for i in fs.get("items") or []]
        if not fs.get("measured"):
            for name in names:
                rows.add("disk", "unknown", YELLOW, name)
            if not names:
                rows.add("disk", "unknown", YELLOW)
            continue
        free = int(fs.get("free_bytes") or 0)
        wanted = need_with_margin(need)
        level, outcome = (RED, "short") if free < wanted else (GREEN, "enough")
        sizes = {"free": free, "need": need, "margin": wanted - need}
        for name in names:
            if name in unread:
                rows.add("disk", "unknown", YELLOW, name)
            if name not in unread or level == RED:
                rows.add("disk", outcome, level, name, **sizes)
        if not names:
            rows.add("disk", outcome, level, **sizes)
    # Names (specification row "Nomi").
    own_ids = {str(i) for i in f.get("own_ids") or []}
    retry_ids = {str(i) for i in f.get("retry_ids") or []}
    retry_at = f.get("retry_at")
    own_volumes = {str(v) for v in f.get("own_volumes") or []}
    retry_volumes = {str(v) for v in f.get("retry_volumes") or []}
    for n in arrival.get("names") or []:
        status = str(n.get("status") or "unspecified")
        subject = {"kind": str(n.get("kind")), "name": str(n.get("name"))}
        filled = subject["kind"] == "volume" and status in ("volume_not_empty", "volume_own")
        if filled and subject["name"] in own_volumes:
            rows.add("names", "own", GREEN, subject)
        elif filled and status == "volume_not_empty" and subject["name"] in retry_volumes:
            rows.add("names", "earlier_attempt", YELLOW, subject, date=retry_at)
        elif status in ("taken", "volume_not_empty", "volume_differs"):
            rows.add("names", "taken", RED, {**subject, "status": status})
        elif status == "volume_empty":
            rows.add("names", "reusable", GREEN, subject)
        elif status == "volume_own":
            own = str(n.get("own_migration_id") or "")
            if own in own_ids:
                rows.add("names", "own", GREEN, subject)
            elif own in retry_ids:
                rows.add("names", "earlier_attempt", YELLOW, subject, date=retry_at)
            else:
                rows.add("names", "taken", RED, {**subject, "status": status})
    for name in f.get("names_taken") or []:
        rows.add("names", "taken", RED, name)
    # Bind folders (specification row "Cartelle in bind").
    own_paths = {str(p) for p in f.get("own_paths") or []}
    retry_paths = {str(p) for p in f.get("retry_paths") or []}
    system = {str(p) for p in f.get("system_binds") or []}
    file_binds = {str(p) for p in f.get("file_binds") or []}
    for p in arrival.get("paths") or []:
        path = str(p.get("path"))
        status = str(p.get("status") or "unspecified")
        if path in system:
            if status == "absent":
                rows.add("binds", "system_missing", YELLOW, path)
            continue
        if path in file_binds:
            if status != "file":
                rows.add("binds", "file_bind", RED, path)
            continue
        if status == "non_empty":
            rows.add("binds", "not_empty", RED, path)
        elif status == "own":
            if path in own_paths:
                rows.add("binds", "own", GREEN, path)
            elif path in retry_paths:
                rows.add("binds", "earlier_attempt", YELLOW, path, date=retry_at)
            else:
                rows.add("binds", "not_empty", RED, path)
        elif status == "file":
            rows.add("binds", "file_bind", RED, path)
        elif status in ("unsupported", "unspecified"):
            rows.add("binds", "unsupported", RED, path)
        elif status in ("absent", "empty"):
            rows.add("binds", "create", GREEN, path)


def _said(row: dict[str, Any]) -> Any:
    """What the user accepts in a row: not the size of an item of a stack that runs, which is
    another one at every check."""
    params = row.get("params") or {}
    if row.get("check") != "copy_source":
        return params
    items = [
        {k: v for k, v in i.items() if k != "size"} if isinstance(i, dict) else i
        for i in params.get("items") or []
    ]
    return {**params, "items": items}


def merge(
    previous: Iterable[dict[str, Any]] | None, new: list[dict[str, Any]], accepted: Iterable[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """P32: a yellow row whose params changed since the last evaluation is marked ``changed``
    and its acceptance dropped; an unchanged row keeps it. Accepted ids of rows that are gone
    or no longer yellow are dropped too."""
    before = {row_id(r): r for r in previous or []}
    keep = set(accepted)
    out = []
    for r in new:
        rid = row_id(r)
        old = before.get(rid)
        r = {**r, "changed": False}
        if r["level"] == YELLOW and old is not None and _said(old) != _said(r):
            r["changed"] = True
            keep.discard(rid)
        out.append(r)
    yellow = {row_id(r) for r in out if r["level"] == YELLOW}
    return out, sorted(i for i in keep if i in yellow)


def verdict(rows: list[dict[str, Any]], accepted: Iterable[str]) -> str | None:
    """None when the rows allow the next step; else ``checks_failed`` (a red row) or
    ``warnings_not_accepted`` (a yellow row not accepted) or ``macvlan_choice_missing``."""
    acc = set(accepted)
    reds = [r for r in rows if r["level"] == RED]
    if reds:
        if all(r["check"] == "macvlan" and r["outcome"] == "parent_missing" for r in reds):
            return "macvlan_choice_missing"
        return "checks_failed"
    if any(r["level"] == YELLOW and row_id(r) not in acc for r in rows):
        return "warnings_not_accepted"
    return None


def changed_rows(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[str]:
    """Ids of rows that are new or red now (used by the switch's recheck)."""
    before = {row_id(r): r for r in old}
    return [
        row_id(r)
        for r in new
        if row_id(r) not in before or before[row_id(r)]["level"] != r["level"]
    ]
