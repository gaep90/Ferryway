"""Pure helpers of a restore plan: items from the copy, names of new volumes, the expected
key, the recreate route, and what the central reads from the copy's definition (volume and
network settings, images, ports, the Portainer body). Nothing here logs or returns definition
text: callers keep the bundle in memory only (design point 34)."""

import hashlib
import ipaddress
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ferryway_central.backup import manifest

VOLUME_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
"""Docker's rule for volume names, at most 128 characters (design point 19)."""
PREDEFINED_NETWORKS = frozenset({"bridge", "host", "none", "default"})
RESTORED_FROM = "io.ferryway.restored-from"
RESTORE_LABEL = "io.ferryway.restore"
COMPOSE_PROJECT = "com.docker.compose.project"


def copy_items(
    copy_manifest: dict[str, Any] | None, op_params: dict[str, Any]
) -> list[dict[str, Any]]:
    """Items of a copy: ``{kind, name, size, files}`` for volumes and binds, ``network_volume``
    (recreate only). Without a manifest (metadata pending) the backup's own lists are used."""
    out: list[dict[str, Any]] = []
    if copy_manifest and isinstance(copy_manifest.get("items"), list):
        for it in copy_manifest["items"]:
            kind = it.get("kind")
            if kind in ("volume", "bind"):
                out.append(
                    {
                        "kind": kind,
                        "name": str(it.get("name", "")),
                        "size": int(it.get("regular_file_bytes") or 0),
                        "files": int(it.get("regular_files") or 0),
                    }
                )
            elif kind == "network_volume":
                out.append({"kind": "network_volume", "name": str(it.get("name", "")), "size": 0})
        return out
    for v in op_params.get("volumes") or []:
        out.append({"kind": "volume", "name": str(v), "size": None, "files": None})
    for b in op_params.get("binds") or []:
        out.append({"kind": "bind", "name": str(b), "size": None, "files": None})
    return out


def suffix(now: datetime, tz: str) -> str:
    """``restore-<yyyymmdd-hhmm>`` in the installation's time zone (agent design owner
    question 3)."""
    try:
        local = now.astimezone(ZoneInfo(tz))
    except (KeyError, ValueError):
        local = now
    return "restore-" + local.strftime("%Y%m%d-%H%M")


def bind_volume_name(stack_name: str, path: str, sfx: str) -> str:
    """``<stack>-<path slug>-<suffix>``: the slug is the path with ``/`` turned into ``_``, cut
    to 48 characters plus 6 hex of its SHA-256 (design point 19)."""
    slug = path.strip("/").replace("/", "_") or "root"
    slug = re.sub(r"[^a-zA-Z0-9_.-]", "_", slug)
    if len(slug) > 48:
        slug = slug[:48] + hashlib.sha256(path.encode()).hexdigest()[:6]
    base = re.sub(r"[^a-zA-Z0-9_.-]", "_", stack_name) or "stack"
    return f"{base}-{slug}-{sfx}"[:128]


def default_items(
    mode: str,
    stack_name: str,
    items: list[dict[str, Any]],
    target_volumes: set[str],
    sfx: str,
) -> list[dict[str, Any]]:
    """Plan items for a mode: every copied item selected (the user may untick some in mode 1);
    mode 1 creates copied volumes missing on the node; mode 2 writes into new volumes; mode
    3 recreates every volume (network volumes without data)."""
    out: list[dict[str, Any]] = []
    for it in items:
        kind, name = it["kind"], it["name"]
        row: dict[str, Any] = {
            "kind": kind,
            "source": name,
            "target": name if kind != "bind" else "",
            "selected": True,
            "create": False,
            "overwrite_confirmed": False,
            "size": it.get("size"),
        }
        if mode == "in_place":
            if kind == "network_volume":
                continue
            row["create"] = kind == "volume" and name not in target_volumes
        elif mode == "new_volumes":
            if kind == "network_volume":
                continue
            row["create"] = True
            if kind == "volume":
                row["target"] = f"{name}-{sfx}"[:128]
            else:
                row["kind"], row["target"] = (
                    "bind_to_volume",
                    bind_volume_name(stack_name, name, sfx),
                )
        else:
            row["create"] = kind in ("volume", "network_volume")
            row["recreate_only"] = kind == "network_volume"
        out.append(row)
    return out


def description(bundle: dict[str, Any] | None) -> dict[str, Any]:
    """The Docker description of a bundle: ``{containers, volumes, networks}`` (empty when
    absent)."""
    docker = (bundle or {}).get("docker")
    if not isinstance(docker, dict):
        return {"containers": [], "volumes": [], "networks": []}
    return {
        "containers": [c for c in docker.get("containers") or [] if isinstance(c, dict)],
        "volumes": [v for v in docker.get("volumes") or [] if isinstance(v, dict)],
        "networks": [n for n in docker.get("networks") or [] if isinstance(n, dict)],
    }


def _str_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items() if v is not None}


def volume_spec(desc: dict[str, Any], name: str) -> dict[str, Any] | None:
    """Driver, options and labels of a copied volume (Compose labels kept, so Compose adopts
    it). Options may hold a secret (CIFS password): they go into the frame only."""
    for v in desc["volumes"]:
        if v.get("Name") == name:
            driver = str(v.get("Driver") or "local")
            return {
                "driver": "" if driver == "local" else driver,
                "driver_opts": _str_map(v.get("Options")),
                "labels": _str_map(v.get("Labels")),
            }
    return None


def project_of(desc: dict[str, Any]) -> str | None:
    for c in desc["containers"]:
        labels = ((c.get("Config") or {}).get("Labels")) or {}
        if isinstance(labels, dict) and labels.get(COMPOSE_PROJECT):
            return str(labels[COMPOSE_PROJECT])
    return None


def container_networks(desc: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for c in desc["containers"]:
        nets = ((c.get("NetworkSettings") or {}).get("Networks")) or {}
        mode = str(((c.get("HostConfig") or {}).get("NetworkMode")) or "")
        if isinstance(nets, dict):
            names.extend(str(n) for n in nets)
        if mode and ":" not in mode:
            names.append(mode)
    return sorted({n for n in names if n and n not in PREDEFINED_NETWORKS})


def networks_needed(desc: dict[str, Any], route: str) -> list[str]:
    """Networks the recreate needs (mode 3 step 2): for the description route every network
    the containers join except the predefined ones; for the Compose and Portainer routes the
    external networks only (those without the project's label: Compose creates its own)."""
    joined = container_networks(desc)
    if route == "agent_description":
        return joined
    project = project_of(desc)
    out: list[str] = []
    for name in joined:
        spec = next((n for n in desc["networks"] if n.get("Name") == name), None)
        labels = _str_map((spec or {}).get("Labels"))
        if project is None or labels.get(COMPOSE_PROJECT) != project:
            out.append(name)
    return out


_DOCKER_POOLS = (
    (ipaddress.IPv4Network("172.16.0.0/12"), 16),
    (ipaddress.IPv4Network("192.168.0.0/16"), 20),
)
"""Where Docker takes the subnet of a network made without one, and how large it is
(``default-address-pools`` when the daemon's configuration names none)."""


def docker_chose(driver: str, pools: list[tuple[str, str]]) -> bool:
    """The subnets (with their range) look like Docker's own choice: inspected, they cannot be
    told from ones the user wrote. Any other subnet is the user's."""
    if driver not in ("", "bridge") or not pools:
        return False
    for subnet, ip_range in pools:
        try:
            net = ipaddress.ip_network(subnet)
        except ValueError:
            return False
        if ip_range or not any(
            isinstance(net, ipaddress.IPv4Network) and net.prefixlen == size and net.subnet_of(pool)
            for pool, size in _DOCKER_POOLS
        ):
            return False
    return True


def _fixed_address(desc: dict[str, Any], name: str) -> bool:
    for c in desc["containers"]:
        nets = ((c.get("NetworkSettings") or {}).get("Networks")) or {}
        ends = (nets.get(name) if isinstance(nets, dict) else None) or {}
        config = ends.get("IPAMConfig") or {}
        if config.get("IPv4Address") or config.get("IPv6Address"):
            return True
    return False


def network_spec(desc: dict[str, Any], name: str) -> dict[str, Any]:
    """Settings of a network for ``restore.network.create`` (an unknown one: a plain bridge). The
    project's own network goes without a subnet that Docker had chosen, unless a container has a
    fixed address there."""
    spec = next((n for n in desc["networks"] if n.get("Name") == name), None) or {}
    ipam = spec.get("IPAM") or {}
    pools = []
    for cfg in (ipam.get("Config") or []) if isinstance(ipam, dict) else []:
        if isinstance(cfg, dict) and cfg.get("Subnet"):
            pools.append(
                {
                    "subnet": str(cfg.get("Subnet") or ""),
                    "gateway": str(cfg.get("Gateway") or ""),
                    "ip_range": str(cfg.get("IPRange") or ""),
                }
            )
    driver = str(spec.get("Driver") or "bridge")
    if (
        project_of(desc) == _str_map(spec.get("Labels")).get(COMPOSE_PROJECT, "")
        and not _fixed_address(desc, name)
        and docker_chose(driver, [(p["subnet"], p["ip_range"]) for p in pools])
    ):
        pools = []
    return {
        "name": name,
        "driver": driver,
        "options": _str_map(spec.get("Options")),
        "labels": _str_map(spec.get("Labels")),
        "internal": bool(spec.get("Internal")),
        "attachable": bool(spec.get("Attachable")),
        "enable_ipv6": bool(spec.get("EnableIPv6")),
        "ipam_driver": ""
        if not isinstance(ipam, dict)
        else str(ipam.get("Driver") or "")
        if str(ipam.get("Driver") or "") != "default"
        else "",
        "ipam": pools,
    }


def images(desc: dict[str, Any]) -> list[str]:
    return sorted(
        {
            str((c.get("Config") or {}).get("Image") or "")
            for c in desc["containers"]
            if (c.get("Config") or {}).get("Image")
        }
    )


def published_ports(desc: dict[str, Any]) -> list[dict[str, Any]]:
    """Host ports the definition publishes: ``{port, protocol}``."""
    out: set[tuple[int, str]] = set()
    for c in desc["containers"]:
        bindings = ((c.get("HostConfig") or {}).get("PortBindings")) or {}
        if not isinstance(bindings, dict):
            continue
        for key, values in bindings.items():
            proto = str(key).split("/")[1] if "/" in str(key) else "tcp"
            for b in values or []:
                port = str((b or {}).get("HostPort") or "")
                if port.isdigit():
                    out.add((int(port), proto))
    return [{"port": p, "protocol": pr} for p, pr in sorted(out)]


def container_names(desc: dict[str, Any]) -> list[str]:
    return sorted(str(c.get("Name") or "").lstrip("/") for c in desc["containers"] if c.get("Name"))


def portainer_route(
    bundle: dict[str, Any] | None, stack_kind: str
) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Whether the copy can be created as a Portainer string stack (section "Portainer
    route"): (possible, reason when not, body when possible: ``name``, ``file``, ``env``)."""
    if stack_kind == "container":
        return False, "single_container", None
    bundle = bundle or {}
    desc = description(bundle)
    project = project_of(desc)
    if not project:
        return False, "portainer_not_expressible", None
    portainer = bundle.get("portainer")
    if isinstance(portainer, dict) and isinstance(portainer.get("file"), str):
        if portainer.get("additional_files"):
            return False, "portainer_additional_files", None
        env = [
            {"name": str(e.get("name")), "value": str(e.get("value", ""))}
            for e in portainer.get("env") or []
            if isinstance(e, dict) and e.get("name")
        ]
        return True, None, {"name": project.lower(), "file": portainer["file"], "env": env}
    compose = bundle.get("compose")
    if not isinstance(compose, dict) or compose.get("missing_files"):
        return False, "portainer_not_expressible", None
    files = compose.get("files") or []
    configs = compose.get("config_files") or []
    if len(configs) != 1:
        return False, "portainer_not_expressible", None
    from ferryway_central.definitions import bundle as bundles

    content: str | None = None
    env_text = ""
    workdir = str(compose.get("working_dir") or "")
    for f in files:
        if not isinstance(f, dict):
            continue
        if f.get("path") == configs[0]:
            content = bundles.file_content(f).decode("utf-8", "replace")
        elif f.get("path") == f"{workdir}/.env":
            env_text = bundles.file_content(f).decode("utf-8", "replace")
    if content is None or _not_expressible(content):
        return False, "portainer_not_expressible", None
    env = []
    for line in env_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env.append({"name": k.strip(), "value": v.strip().strip('"').strip("'")})
    return True, None, {"name": project.lower(), "file": content, "env": env}


# Conservative on purpose (no YAML parser): any value that starts with "./", "../" or "~/"
# (short or long volume syntax, quoted or not) sends the copy to the agent route, even when it
# is not a bind source; so does any of the keys below, also as the first key of a list item.
_RELATIVE_PATH = re.compile(r"""(?:^|[\s'"\[,:=])(?:\.{1,2}|~)/""", re.MULTILINE)
_KEYS = re.compile(r"^[\s-]*['\"]?(env_file|extends|include|build)['\"]?\s*:", re.MULTILINE)


def _not_expressible(content: str) -> bool:
    """No ``env_file:``, ``extends:``, ``include:``, ``build:`` and no relative or home
    path."""
    return bool(_KEYS.search(content) or _RELATIVE_PATH.search(content))


def agent_route(bundle: dict[str, Any] | None) -> str:
    """``agent_compose`` when the copy's Compose files are complete, else the description."""
    compose = (bundle or {}).get("compose")
    if (
        isinstance(compose, dict)
        and compose.get("config_files")
        and not compose.get("missing_files")
    ):
        return "agent_compose"
    return "agent_description"


def bind_snapshot_path(path: str) -> str:
    return manifest.bind_path(path)
