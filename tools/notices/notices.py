"""Generate THIRD-PARTY-NOTICES.md from the lock files and the pinned tools.

Sources, all in the repository:
- central/uv.lock: the Python packages installed in the central image (the project's
  dependencies and their dependencies for Linux on CPython 3.13, without the ``dev`` extra);
  licences from the installed package metadata (the central's virtual environment);
- agent/go.mod and tools/recover/go.mod: the Go modules required by the two binaries; licences
  from the licence file of each module in the Go module cache;
- web/package-lock.json: the npm packages of the web interface (``dependencies`` and what they
  pull in; dev and optional entries left out, except the dev packages whose output is part of
  the bundle, ``BUNDLED_DEV``); licences from the lock file;
- deploy/central/Dockerfile, deploy/agent/Dockerfile, deploy/central/compose.yaml: the tool
  versions, and deploy/licenses/<tool>-<version>/SOURCE: their licences.

Usage (``./dev notices`` runs it in the toolchain containers):
    python notices.py [--root DIR] [--go-modcache DIR]   write THIRD-PARTY-NOTICES.md
    python notices.py --check                            exit 1 when the file is stale

``--check`` and the test ``central/tests/test_third_party_notices.py`` take the Go licences
from the committed file (no module cache there): a new Go module makes them fail until
``./dev notices`` has been run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

NOTICES = "THIRD-PARTY-NOTICES.md"
DOC_DIR = "/usr/share/doc/ferryway"
# Dev packages whose output ends up in the built web interface: Tailwind's generated CSS and
# Vite's small runtime helpers. Same list in tools/notices/web-licences.mjs.
BUNDLED_DEV = ("tailwindcss", "vite")
GO_MODULES = (("agent", "agent"), ("tools/recover", "ferryway-recover"))
# Licence names found in package metadata, as SPDX identifiers. An unknown name stops the
# generator: check the package's licence and add it here.
LICENCE_NAMES = {
    "MIT": "MIT",
    "MIT License": "MIT",
    "BSD-3-Clause": "BSD-3-Clause",
    "3-Clause BSD License": "BSD-3-Clause",
    "Apache-2.0": "Apache-2.0",
    "Apache Software License": "Apache-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
}
# Linux on CPython 3.13, both image architectures: a dependency counts when its marker holds
# on either of them.
_MARKER_ENVIRONMENTS = [
    {
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        "os_name": "posix",
        "sys_platform": "linux",
        "platform_system": "Linux",
        "python_version": "3.13",
        "python_full_version": "3.13.0",
        "platform_machine": machine,
        "extra": "",
    }
    for machine in ("x86_64", "aarch64")
]


class NoticeError(Exception):
    pass


@dataclass(frozen=True)
class Row:
    component: str
    version: str
    licence: str
    where: str


# --- tools -----------------------------------------------------------------------------------


def _find(pattern: str, path: Path) -> str:
    m = re.search(pattern, path.read_text(), re.MULTILINE)
    if not m:
        raise NoticeError(f"{path}: no match for {pattern!r}")
    return m.group(1)


def tool_pins(root: Path) -> dict[str, dict[str, str]]:
    """Versions of the third-party programs, per image, as pinned in the deploy files."""
    central = root / "deploy/central/Dockerfile"
    agent = root / "deploy/agent/Dockerfile"
    return {
        "central": {
            "restic": _find(r"^COPY --from=restic/restic:(\S+) ", central),
            "rclone": _find(r"^COPY --from=rclone/rclone:(\S+) ", central),
        },
        "agent": {
            "restic": _find(r"^ARG RESTIC_VERSION=(\S+)$", agent),
            "compose": _find(r"^ARG COMPOSE_VERSION=v(\S+)$", agent),
        },
        "proxy": {
            "caddy": _find(r"^\s+image: caddy:(\S+)$", root / "deploy/central/compose.yaml"),
        },
    }


def vendored_licence(root: Path, tool: str, version: str) -> tuple[str, list[str]]:
    """Licence identifier and licence files of deploy/licenses/<tool>-<version>/."""
    d = root / "deploy/licenses" / f"{tool}-{version}"
    source = d / "SOURCE"
    if not source.is_file():
        raise NoticeError(f"{source} missing: vendor the licence texts of {tool} {version}")
    fields: dict[str, list[str]] = {}
    for line in source.read_text().splitlines():
        if not line.startswith(" ") and ": " in line:
            key, value = line.split(": ", 1)
            fields.setdefault(key, []).append(value.strip())
    files = fields.get("file", [])
    for name in files:
        if not (d / name).is_file():
            raise NoticeError(f"{d / name} listed in SOURCE but missing")
    if not files or "licence" not in fields:
        raise NoticeError(f"{source}: needs a licence line and at least one file line")
    return fields["licence"][0], files


_TOOL_NAMES = {
    "restic": "restic",
    "rclone": "rclone",
    "compose": "Docker Compose",
    "caddy": "Caddy",
}


def tool_rows(root: Path) -> list[Row]:
    pins = tool_pins(root)
    by_version: dict[tuple[str, str], list[str]] = {}
    for image, tools in pins.items():
        for tool, version in tools.items():
            by_version.setdefault((tool, version), []).append(image)
    rows = []
    for (tool, version), images in sorted(by_version.items()):
        licence, _ = vendored_licence(root, tool, version)
        doc = f"`{DOC_DIR}/third-party/{tool}-{version}/`"
        if images == ["proxy"]:
            where = "internal proxy of `compose.yaml` (official image, not rebuilt)"
        else:
            where = " and ".join(f"{i} image" for i in images) + f"; text in {doc}"
        rows.append(Row(_TOOL_NAMES[tool], version, licence, where))
    return rows


def base_rows(root: Path) -> list[Row]:
    python_image = _find(r"^ARG PYTHON_IMAGE=(\S+)$", root / "deploy/central/Dockerfile")
    go_version = _find(r"^ARG GO_VERSION=(\S+)$", root / "deploy/agent/Dockerfile")
    py_version = python_image.split(":", 1)[1].split("-", 1)[0]
    return [
        Row(
            "Go standard library and runtime",
            go_version,
            "BSD-3-Clause",
            "agent and `ferryway-recover` binaries; text in "
            f"`{DOC_DIR}/third-party/go/std/` (agent image)",
        ),
        Row(
            "CA certificates (Alpine `ca-certificates`)",
            f"builder `golang:{go_version}-alpine`",
            "MPL-2.0",
            "agent image, `/etc/ssl/certs/ca-certificates.crt`",
        ),
        Row(
            "CPython",
            py_version,
            "PSF-2.0",
            f"central image, base `{python_image}`",
        ),
        Row(
            "Debian packages of the base image",
            f"`{python_image}`",
            "various",
            "central image; each package's terms in `/usr/share/doc/<package>/copyright`",
        ),
    ]


# --- Python ----------------------------------------------------------------------------------


def _marker_holds(marker: str | None) -> bool:
    if not marker:
        return True
    from packaging.markers import Marker

    m = Marker(marker)
    return any(m.evaluate(env) for env in _MARKER_ENVIRONMENTS)


def python_packages(root: Path) -> list[tuple[str, str]]:
    """(name, version) of the packages uv installs in the central image."""
    lock = tomllib.loads((root / "central/uv.lock").read_text())
    packages: dict[str, list[dict[str, Any]]] = {}
    for p in lock["package"]:
        packages.setdefault(p["name"], []).append(p)
    project = next(p for p in lock["package"] if "editable" in p["source"])

    def pick(dep: dict[str, Any]) -> dict[str, Any]:
        candidates = packages[dep["name"]]
        if "version" in dep:
            candidates = [c for c in candidates if c["version"] == dep["version"]]
        if len(candidates) != 1:
            raise NoticeError(f"uv.lock: cannot resolve {dep}")
        return candidates[0]

    seen: set[tuple[str, str]] = set()
    todo: list[tuple[dict[str, Any], str | None]] = [(project, None)]
    done: set[tuple[str, str | None]] = set()
    while todo:
        pkg, extra = todo.pop()
        key = (str(pkg["name"]), extra)
        if key in done:
            continue
        done.add(key)
        if pkg is not project:
            seen.add((str(pkg["name"]), str(pkg["version"])))
        if extra is None:
            deps = pkg.get("dependencies", [])
        else:
            deps = pkg.get("optional-dependencies", {}).get(extra, [])
        for dep in deps:
            if not _marker_holds(dep.get("marker")):
                continue
            target = pick(dep)
            todo.append((target, None))
            for e in dep.get("extra", []):
                todo.append((target, e))
    return sorted(seen)


def python_licence(name: str, version: str) -> str:
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        raise NoticeError(f"{name} is not installed: run ./dev py-sync") from None
    if dist.version != version:
        raise NoticeError(f"{name} {dist.version} installed, {version} locked: run ./dev py-sync")
    md = dist.metadata
    expression = md.get("License-Expression")
    if expression:
        return " ".join(expression.split())
    text = (md.get("License") or "").strip()
    if text in LICENCE_NAMES:
        return LICENCE_NAMES[text]
    for classifier in md.get_all("Classifier") or []:
        if classifier.startswith("License :: OSI Approved :: "):
            name_ = classifier.rsplit(" :: ", 1)[1]
            if name_ in LICENCE_NAMES:
                return LICENCE_NAMES[name_]
    raise NoticeError(
        f"no known licence in the metadata of {name} {version}: check it and add the name "
        "to LICENCE_NAMES"
    )


def python_rows(root: Path, licence: Callable[[str, str], str] = python_licence) -> list[Row]:
    return [
        Row(name, version, licence(name, version), "central image")
        for name, version in python_packages(root)
    ]


# --- Go --------------------------------------------------------------------------------------


def go_requires(root: Path, module_dir: str) -> list[tuple[str, str]]:
    """(path, version) of every module required in <module_dir>/go.mod."""
    text = (root / module_dir / "go.mod").read_text()
    found: list[tuple[str, str]] = []
    in_block = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if line == "require (":
            in_block = True
        elif in_block and line == ")":
            in_block = False
        elif in_block and line:
            path, version = line.split()[:2]
            found.append((path, version))
        elif line.startswith("require "):
            path, version = line.split()[1:3]
            found.append((path, version))
    return sorted(found)


def _escape(s: str) -> str:
    return re.sub(r"[A-Z]", lambda m: "!" + m.group(0).lower(), s)


_GO_LICENCE_FILES = ("LICENSE", "LICENSE.txt", "LICENSE.md", "LICENCE", "COPYING")


def classify_licence(text: str) -> str:
    t = " ".join(text.split())
    if "Apache License" in t and "Version 2.0" in t:
        return "Apache-2.0"
    if "Mozilla Public License Version 2.0" in t or "Mozilla Public License, version 2.0" in t:
        return "MPL-2.0"
    if "Permission is hereby granted, free of charge" in t:
        return "MIT"
    if re.search(
        r"Permission to use, copy, modify, and(/or)? distribute this software for any "
        r"purpose with or without fee",
        t,
    ):
        return "ISC"
    if "Redistribution and use in source and binary forms" in t:
        if "Neither the name" in t or "names of its contributors" in t:
            return "BSD-3-Clause"
        return "BSD-2-Clause"
    raise NoticeError("licence text not recognised")


def go_licence_from_cache(modcache: Path) -> Callable[[str, str], str]:
    def lookup(path: str, version: str) -> str:
        d = modcache / f"{_escape(path)}@{_escape(version)}"
        if not d.is_dir():
            raise NoticeError(f"{d} missing: run ./dev notices (it downloads the Go modules)")
        for name in _GO_LICENCE_FILES:
            f = d / name
            if f.is_file():
                try:
                    return classify_licence(f.read_text(errors="replace"))
                except NoticeError:
                    raise NoticeError(f"{f}: licence text not recognised") from None
        raise NoticeError(f"{d}: no licence file")

    return lookup


def go_rows(root: Path, licence: Callable[[str, str], str]) -> list[Row]:
    where: dict[tuple[str, str], list[str]] = {}
    for module_dir, binary in GO_MODULES:
        for req in go_requires(root, module_dir):
            where.setdefault(req, []).append(binary)
    return [
        Row(path, version, licence(path, version), " and ".join(binaries))
        for (path, version), binaries in sorted(where.items())
    ]


# --- npm -------------------------------------------------------------------------------------


def npm_rows(root: Path) -> list[Row]:
    lock = json.loads((root / "web/package-lock.json").read_text())
    rows: set[Row] = set()
    for key, p in lock["packages"].items():
        if not key:
            continue
        name = key.rsplit("node_modules/", 1)[1]
        top_level = key == f"node_modules/{name}"
        shipped = not (p.get("dev") or p.get("optional") or p.get("devOptional"))
        if not shipped and not (top_level and name in BUNDLED_DEV):
            continue
        licence = p.get("license")
        if not isinstance(licence, str) or not licence:
            raise NoticeError(f"package-lock.json: no licence for {key}")
        where = "web interface (central image)"
        if not shipped:
            where += ", generated code only"
        rows.add(Row(name, p["version"], licence, where))
    return sorted(rows, key=lambda r: (r.component, r.version))


# --- rendering -------------------------------------------------------------------------------

_LOCATIONS = [
    (
        f"`{DOC_DIR}/LICENSE`, `{DOC_DIR}/THIRD-PARTY-NOTICES.md`",
        "Ferryway's licence and this file (both images)",
    ),
    (
        f"`{DOC_DIR}/third-party/<tool>-<version>/`",
        "restic, rclone (central) and restic, Docker Compose (agent): texts from the upstream "
        "repositories at the release tag, kept in `deploy/licenses/` with their source address "
        "and checksum",
    ),
    (
        f"`{DOC_DIR}/third-party/web/<package>@<version>/`",
        "central: the licence files of the npm packages below, as published in each package "
        "(`@vue/devtools-api` 6.6.4 publishes none: the text of its upstream repository at the "
        "release tag, kept in `deploy/licenses/npm/`)",
    ),
    (
        "`/opt/ferryway/venv/lib/python3.13/site-packages/<package>.dist-info/`",
        "central: the licence files of the Python packages below, as published in each wheel "
        "(in `licenses/` or at the top of the folder)",
    ),
    (
        f"`{DOC_DIR}/third-party/go/<module>@<version>/`",
        "agent: the licence files of the Go modules linked into the agent binary, and of the Go "
        "standard library (`go/std/`)",
    ),
]

_HEADER = """# Third-party notices

Generated by `./dev notices` from `central/uv.lock`, `agent/go.mod`, `tools/recover/go.mod`,
`web/package-lock.json` and the tool versions pinned in `deploy/`. Do not edit by hand: a test
(`central/tests/test_third_party_notices.py`) fails when this file no longer matches them.

Ferryway itself is licensed under the GNU Affero General Public License v3 (`LICENSE`).

Where the licence texts are in the images:

| Path | Content |
| --- | --- |
""" + "".join(f"| {path} | {content} |\n" for path, content in _LOCATIONS)


_TOOL_LIBRARIES = (
    "restic, rclone, Docker Compose and Caddy are Go programs, copied or used as their projects "
    "release them. **Not listed here yet**: the Go libraries compiled into them, whose own "
    "licences and notices apply too. `go version -m <program>` prints the exact list from each "
    "binary; the list and the licence texts are added before any Ferryway image is published.\n"
)


def _table(rows: Iterable[Row]) -> str:
    lines = ["| Component | Version | Licence | Where |", "| --- | --- | --- | --- |"]
    lines += [f"| {r.component} | {r.version} | {r.licence} | {r.where} |" for r in rows]
    return "\n".join(lines) + "\n"


def render(
    root: Path,
    go_licence: Callable[[str, str], str],
    python_licence: Callable[[str, str], str] = python_licence,
) -> str:
    parts = [
        _HEADER,
        "## Programs and base images\n",
        _TOOL_LIBRARIES,
        _table(tool_rows(root) + base_rows(root)),
        "## Python packages (central)\n",
        "The packages of `central/uv.lock` installed in the central image (Linux, CPython 3.13, "
        "no dev extra). The `psycopg-binary` wheel also carries the PostgreSQL client library "
        "`libpq` and the libraries it links (OpenSSL, Kerberos, OpenLDAP, Cyrus SASL, "
        "libxcrypt, keyutils) in `site-packages/psycopg_binary.libs/`; the wheel ships no "
        "licence texts for them.\n",
        _table(python_rows(root, python_licence)),
        "## Go modules (agent, ferryway-recover)\n",
        "Every module required in `agent/go.mod` and `tools/recover/go.mod` (some, such as "
        "Windows-only ones, are not linked into the Linux binaries). `ferryway-recover` uses "
        "the standard library only.\n",
        _table(go_rows(root, go_licence)),
        "## npm packages (web interface)\n",
        "The packages of `web/package-lock.json` reached from `dependencies` (dev and "
        "platform-specific optional entries left out), plus the build tools whose output is "
        "part of the bundle.\n",
        _table(npm_rows(root)),
    ]
    return "\n".join(parts)


def go_licences_from(text: str) -> Callable[[str, str], str]:
    """Go licences recorded in a notices file, for checks without a module cache."""
    section = text.split("## Go modules", 1)[-1].split("\n## ", 1)[0]
    known: dict[tuple[str, str], str] = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0] not in ("Component", "---"):
            known[(cells[0], cells[1])] = cells[2]

    def lookup(path: str, version: str) -> str:
        try:
            return known[(path, version)]
        except KeyError:
            raise NoticeError(f"{path} {version} not in {NOTICES}: run ./dev notices") from None

    return lookup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--go-modcache", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    root: Path = args.root
    target = root / NOTICES
    try:
        if args.check:
            current = target.read_text() if target.is_file() else ""
            if render(root, go_licences_from(current)) != current:
                print(f"{NOTICES} is stale: run ./dev notices", file=sys.stderr)
                return 1
            return 0
        modcache = args.go_modcache or root / ".cache/go-mod"
        target.write_text(render(root, go_licence_from_cache(modcache)))
    except NoticeError as e:
        print(f"notices: {e}", file=sys.stderr)
        return 1
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
