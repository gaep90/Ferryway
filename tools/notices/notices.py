"""Generate THIRD-PARTY-NOTICES.md from the lock files and the pinned tools.

Sources, all in the repository:
- central/uv.lock: the Python packages installed in the central image (the project's
  dependencies and their dependencies for Linux on CPython 3.13, without the ``dev`` extra);
  licences from the installed package metadata (the central's virtual environment);
- agent/go.mod, tools/nfs/go.mod and tools/recover/go.mod: the Go modules of the binaries; licences
  from the licence file of each module in the Go module cache;
- web/package-lock.json: the npm packages of the web interface (``dependencies`` and what they
  pull in; dev and optional entries left out, except the dev packages whose output is part of
  the bundle, ``BUNDLED_DEV``); licences from the lock file;
- deploy/central/Dockerfile, deploy/agent/Dockerfile, deploy/central/compose.yaml: the tool
  versions, and deploy/licenses/<tool>-<version>/SOURCE: their licences;
- deploy/licenses/<tool>-<version>/MODULES: the Go modules linked into restic, rclone and Docker
  Compose, written by ``--collect`` from the pinned binaries;
- deploy/licenses/<package>-<version>/LIBRARIES: the native libraries inside a Python wheel, kept
  by hand;
- deploy/licenses/texts/: the licence texts of those two lists, each stored once and named after
  the start of its SHA-256.

Usage (``./dev notices`` and ``./dev notices-collect`` run it in the toolchain containers):
    python notices.py [--root DIR] [--go-modcache DIR]   write THIRD-PARTY-NOTICES.md
    python notices.py --check                            exit 1 when the file is stale
    python notices.py --collect DIR                      write MODULES and texts/ (network)

``--check`` and the test ``central/tests/test_third_party_notices.py`` take the Go licences
from the committed file (no module cache there): a new Go module makes them fail until
``./dev notices`` has been run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any

NOTICES = "THIRD-PARTY-NOTICES.md"
DOC_DIR = "/usr/share/doc/ferryway"
# Dev packages whose output ends up in the built web interface: Tailwind's generated CSS and
# Vite's small runtime helpers. Same list in tools/notices/web-licences.mjs.
BUNDLED_DEV = ("tailwindcss", "vite")
GO_MODULES = (
    ("agent", "agent"),
    ("tools/recover", "ferryway-recover"),
    ("tools/nfs", "ferryway-nfs"),
)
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
            "agent, `ferryway-nfs` and `ferryway-recover` binaries; text in "
            f"`{DOC_DIR}/third-party/go/std/` (both images)",
        ),
        Row(
            "CA certificates (Alpine `ca-certificates`)",
            f"builder `golang:{go_version}-alpine`",
            "MPL-2.0",
            "agent image, `/etc/ssl/certs/ca-certificates.crt`",
        ),
        Row(
            "libnfs",
            "Debian package `libnfs-dev`, version in the `VERSION` file",
            "LGPL-2.1-or-later",
            "central image, linked into `/usr/bin/ferryway-nfs`, whose source is `tools/nfs`: "
            f"text in `{DOC_DIR}/third-party/libnfs/`",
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


# --- libraries inside the programs and the wheels --------------------------------------------

# Python packages whose wheels hold native libraries under other licences than their own.
NATIVE_WHEELS = ("argon2-cffi-bindings", "cryptography", "psycopg-binary")
# Pinned image of each Go program, as in the Dockerfiles, and its main package.
PROGRAMS = {
    "restic": ("restic/restic:{}", "github.com/restic/restic/"),
    "rclone": ("rclone/rclone:{}", "github.com/rclone/rclone"),
    "compose": ("docker/compose-bin:v{}", "github.com/docker/compose/"),
}
_PLATFORMS = ("linux/amd64", "linux/arm64")
_COLLECT = "run ./dev notices-collect"


@dataclass(frozen=True)
class BuildInfo:
    """What ``go version -m`` prints for one program."""

    go: str
    path: str
    main: str
    main_version: str
    modules: dict[tuple[str, str], str]  # (path, version) -> h1 checksum


@dataclass(frozen=True)
class Module:
    path: str
    version: str
    checksum: str
    licences: tuple[str, ...]
    texts: tuple[tuple[str, str], ...]  # (file in the module, name in texts/)


@dataclass
class Library:
    name: str
    version: str = ""
    platforms: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    licence: str = ""
    texts: list[tuple[str, str, str]] = field(default_factory=list)  # (file, name in texts/, URL)


@dataclass
class WheelLibraries:
    wheels: dict[str, str]  # platform -> SHA-256 of the wheel
    libraries: list[Library]


def parse_go_version_m(text: str) -> BuildInfo:
    lines = text.splitlines()
    first = re.fullmatch(r"\S+: (go\d\S*)", lines[0]) if lines else None
    if not first:
        raise NoticeError(f"not the output of go version -m: {text[:80]!r}")
    path = main = main_version = ""
    modules: dict[tuple[str, str], str] = {}
    previous: tuple[str, str] | None = None
    pending: str | None = None  # dep line without checksum: valid only when replaced
    for line in lines[1:]:
        kind, *cells = line.removeprefix("\t").split("\t")
        if pending and kind != "=>":
            raise NoticeError(f"go version -m: no checksum for {pending}")
        if kind == "path":
            path = cells[0]
        elif kind == "mod":
            main, main_version = cells[0], cells[1]
        elif kind in ("dep", "=>"):
            if kind == "=>":
                if previous is None:
                    raise NoticeError(f"go version -m: replacement without a module: {line!r}")
                modules.pop(previous, None)
                pending = None
            if len(cells) < 2:
                raise NoticeError(f"go version -m: cannot read {line!r}")
            previous = (cells[0], cells[1])
            checksum = cells[2] if len(cells) > 2 else ""
            if checksum.startswith("h1:"):
                modules[previous] = checksum
            elif kind == "dep":
                pending = "@".join(previous)
            else:
                raise NoticeError(f"go version -m: no checksum for {cells[0]}")
        elif kind != "build":
            raise NoticeError(f"go version -m: unknown line {line!r}")
    if pending:
        raise NoticeError(f"go version -m: no checksum for {pending}")
    if not (path and main and modules):
        raise NoticeError("go version -m: no main module or no dependencies")
    return BuildInfo(first.group(1), path, main, main_version, modules)


def wheel_pins(root: Path) -> dict[str, str]:
    versions = dict(python_packages(root))
    return {name: versions[name] for name in NATIVE_WHEELS if name in versions}


def _program_file(root: Path, tool: str, version: str) -> list[str]:
    path = root / "deploy/licenses" / f"{tool}-{version}" / "MODULES"
    if not path.is_file():
        raise NoticeError(f"{path} missing: {_COLLECT}")
    lines = path.read_text().splitlines()
    if f"program: {tool} {version}" not in lines:
        raise NoticeError(f"{path} is not the list of {tool} {version}: {_COLLECT}")
    return lines


def program_modules(root: Path, tool: str, version: str) -> list[Module]:
    """The Go modules linked into a pinned program; the first is the Go standard library."""
    modules = []
    for line in _program_file(root, tool, version):
        cells = line.split("\t")
        if len(cells) != 5:
            continue
        path, mod_version, checksum, licences, texts = cells
        files = []
        for item in texts.split(" "):
            name, _, text = item.rpartition("=")
            files.append((name, text))
        modules.append(
            Module(path, mod_version, checksum, tuple(licences.split(", ")), tuple(files))
        )
    if not modules:
        raise NoticeError(f"no modules listed for {tool} {version}: {_COLLECT}")
    return modules


def wheel_libraries(root: Path, name: str) -> WheelLibraries:
    version = wheel_pins(root)[name]
    path = root / "deploy/licenses" / f"{name}-{version}" / "LIBRARIES"
    if not path.is_file():
        raise NoticeError(f"{path} missing: list the native libraries of {name} {version}")
    out = WheelLibraries({}, [])
    head: dict[str, str] = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        key, sep, value = line.strip().partition(": ")
        lib = out.libraries[-1] if out.libraries else None
        if not sep:
            raise NoticeError(f"{path}:{number}: cannot read {line!r}")
        if key == "library":
            out.libraries.append(Library(value))
        elif lib is None:
            if key == "wheel":
                platform, digest = value.split()
                out.wheels[platform] = digest
            else:
                head[key] = value
        elif key == "text":
            file, text, url = value.split()
            lib.texts.append((file, text + ".txt", url))
        elif key in ("platforms", "files"):
            setattr(lib, key, value.split())
        elif key in ("version", "licence"):
            setattr(lib, key, value)
        elif key != "evidence":
            raise NoticeError(f"{path}:{number}: unknown key {key!r}")
    if (head.get("component"), head.get("version")) != (name, version):
        raise NoticeError(f"{path} is not the list of {name} {version}")
    for lib in out.libraries:
        if not (lib.version and lib.licence and lib.texts and lib.platforms):
            raise NoticeError(f"{path}: {lib.name}: version, licence, platforms or text missing")
    lock = tomllib.loads((root / "central/uv.lock").read_text())
    locked = next(p for p in lock["package"] if p["name"] == name)
    hashes = {w["hash"].removeprefix("sha256:") for w in locked["wheels"]}
    if not set(out.wheels.values()) <= hashes:
        raise NoticeError(f"{path}: the wheels of {name} in uv.lock are other files: check it")
    return out


def check_texts(root: Path) -> None:
    """Every text named by a list is in the store and unchanged, and none is left over."""
    store = root / "deploy/licenses/texts"
    used: set[str] = set()
    for tool, version in _programs(root):
        for module in program_modules(root, tool, version):
            used |= {text + ".txt" for _, text in module.texts}
    for name in wheel_pins(root):
        for lib in wheel_libraries(root, name).libraries:
            used |= {text for _, text, _ in lib.texts}
    present = {p.name for p in store.iterdir()} if store.is_dir() else set()
    if used != present:
        raise NoticeError(
            f"{store}: missing {sorted(used - present)}, unused {sorted(present - used)}: "
            + _COLLECT
        )
    for name in present:
        if _text_name((store / name).read_bytes()) + ".txt" != name:
            raise NoticeError(f"{store / name} was changed: its name is the start of its SHA-256")


def _text_name(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _programs(root: Path) -> list[tuple[str, str]]:
    pins = tool_pins(root)
    return sorted({(t, v) for image in ("central", "agent") for t, v in pins[image].items()})


def bundled_rows(root: Path) -> list[Row]:
    where: dict[tuple[str, str], list[str]] = {}
    licences: dict[tuple[str, str], tuple[str, ...]] = {}
    for tool, version in _programs(root):
        for m in program_modules(root, tool, version):
            where.setdefault((m.path, m.version), []).append(_TOOL_NAMES[tool])
            licences[(m.path, m.version)] = m.licences
    return [
        Row(path, version, ", ".join(licences[(path, version)]), ", ".join(programs))
        for (path, version), programs in sorted(where.items())
    ]


def wheel_library_rows(root: Path) -> list[Row]:
    rows = []
    for name in wheel_pins(root):
        for lib in wheel_libraries(root, name).libraries:
            where = f"`{name}` wheel"
            if tuple(lib.platforms) != _PLATFORMS:
                where += f", {' '.join(lib.platforms)}"
            rows.append(Row(lib.name, lib.version, lib.licence, where))
    return rows


# Titles and fixed sentences of the licences found in the collected modules, in one line.
_LICENCE_MARKS = (
    ("AGPL-3.0", r"GNU AFFERO GENERAL PUBLIC LICENSE Version 3"),
    ("GPL-2.0", r"GNU GENERAL PUBLIC LICENSE Version 2"),
    ("GPL-3.0", r"GNU GENERAL PUBLIC LICENSE Version 3"),
    ("LGPL-2.1", r"GNU LESSER GENERAL PUBLIC LICENSE Version 2\.1"),
    ("LGPL-3.0", r"GNU LESSER GENERAL PUBLIC LICENSE Version 3"),
    ("Apache-2.0", r"Apache License,? Version 2\.0"),
    ("MPL-2.0", r"Mozilla Public License,? [Vv]ersion 2\.0"),
    ("CC0-1.0", r"CC0 1\.0"),
    ("CC-BY-SA-4.0", r"Attribution-ShareAlike 4\.0 International"),
    ("MIT", r"Permission is hereby granted, free of charge"),
    ("ISC", r"Permission to use, copy, modify, and(/or)? distribute this software for any purpose"),
    ("Unlicense", r"This is free and unencumbered software released into the public domain"),
)


def licences_in(text: str) -> list[str]:
    """Every licence whose wording is in the text: a file may hold those of copied code too."""
    t = " ".join(text.split())
    found = {name for name, mark in _LICENCE_MARKS if re.search(mark, t)}
    if "Redistribution and use in source and binary forms" in t:
        three = re.search(r"Neither the name|names? of its contributors", t)
        found.add("BSD-3-Clause" if three else "BSD-2-Clause")
    if not found:
        raise NoticeError("licence text not recognised")
    return sorted(found)


# LICENSE, COPYING.md, LICENSE_BSD-2.txt, GO_LICENSE, UNLICENSE. Notices are kept but not
# classified.
_LICENCE_FILE = re.compile(r"(.*[-_])?((un)?licen[cs]es?|copying)([-_.].*)?", re.I)
_NOTICE_FILE = re.compile(
    r"(third[-_]party.*|(.*[-_])?(notices?|patents|copyright)([-_.].*)?)", re.I
)
_CODE = re.compile(r"\.(go|py|js|ts|sh|json|ya?ml|csv|tmpl|tpl|proto|prototext|license)$", re.I)
_NOT_COMPILED = re.compile(r"\..*|testdata|tests?|_?examples?")


def module_texts(directory: Path) -> tuple[list[str], dict[str, bytes]]:
    """Licences and licence, notice and patent files of a module, subfolders included."""
    texts: dict[str, bytes] = {}
    licences: set[str] = set()
    for folder, subfolders, files in os.walk(directory):
        subfolders[:] = sorted(d for d in subfolders if not _NOT_COMPILED.fullmatch(d))
        for name in sorted(files):
            is_notice = _NOTICE_FILE.fullmatch(name)
            if _CODE.search(name) or not (is_notice or _LICENCE_FILE.fullmatch(name)):
                continue
            path = Path(folder) / name
            data = path.read_bytes()
            if not is_notice:
                try:
                    licences |= set(licences_in(data.decode(errors="replace")))
                except NoticeError:
                    raise NoticeError(f"{path}: licence text not recognised") from None
            texts[str(path.relative_to(directory)).replace(" ", "_")] = data
    if not licences:
        raise NoticeError(f"{directory}: no licence file")
    return sorted(licences), texts


def _fetch(url: str) -> bytes:
    # A generic name: git.kernel.org refuses the default one of urllib.
    if not url.startswith("https://"):
        raise NoticeError(f"{url}: not an https address")
    request = urllib.request.Request(  # noqa: S310 - https only, checked above
        url, headers={"User-Agent": "licence-text-fetch/1"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:  # noqa: S310
            return bytes(answer.read())
    except OSError as e:
        raise NoticeError(f"{url}: {e}") from None


def collect(root: Path, work: Path) -> None:
    """Write MODULES of each program and texts/, from what ``./dev notices-collect`` left in
    ``work``: <tool>-<arch>.image (reference and digest), <tool>-<arch> (the program),
    <tool>-<arch>.txt (go version -m) and mod/ (the Go module cache with their sources)."""
    store = root / "deploy/licenses/texts"
    old = {p.name: p.read_bytes() for p in store.iterdir()} if store.is_dir() else {}
    texts: dict[str, bytes] = {}

    def keep(data: bytes) -> str:
        name = _text_name(data)
        if texts.setdefault(name + ".txt", data) != data:
            raise NoticeError(f"two texts named {name}")
        return name

    lists: dict[Path, str] = {}
    std: dict[str, str] = {}
    for tool, version in _programs(root):
        image, main_package = PROGRAMS[tool]
        out = [
            f"# Go modules linked into {tool} {version}, read from the program with go version -m.",
            "# Written by ./dev notices-collect: do not edit. One line per module, tab separated:",
            "# module, version, checksum of its source, licences found, its licence files, each",
            "# with the start of the SHA-256 of its text (../texts/<start>.txt).",
            f"program: {tool} {version}",
        ]
        go = ""
        modules: dict[tuple[str, str], str] = {}
        for platform in _PLATFORMS:
            base = work / f"{tool}-{platform.split('/')[1]}"
            reference, digest = base.with_name(base.name + ".image").read_text().split()
            if reference != image.format(version):
                raise NoticeError(f"{base}: from {reference}, not {image.format(version)}")
            info = parse_go_version_m(base.with_name(base.name + ".txt").read_text())
            released = info.main_version.removesuffix("+dirty")
            if not f"{info.path}/".startswith(main_package) or released not in (
                "(devel)",
                f"v{version}",
            ):
                raise NoticeError(f"{base}: holds {info.path} {info.main_version}")
            if go not in ("", info.go):
                raise NoticeError(f"{tool}: built with {go} and {info.go}")
            go = info.go
            for key, checksum in info.modules.items():
                if modules.setdefault(key, checksum) != checksum:
                    raise NoticeError(f"{tool}: two checksums for {key}")
            sha256 = hashlib.sha256(base.read_bytes()).hexdigest()
            out.append(f"image: {platform} {reference}@{digest}")
            out.append(f"binary: {platform} sha256:{sha256}")
        if go not in std:
            address = f"https://raw.githubusercontent.com/golang/go/{go}"
            files = {f: keep(_fetch(f"{address}/{f}")) for f in ("LICENSE", "PATENTS")}
            std[go] = " ".join(f"{f}={text}" for f, text in files.items())
        out.append(f"Go standard library\t{go}\t-\tBSD-3-Clause\t{std[go]}")
        for (path, mod_version), checksum in sorted(modules.items()):
            escaped, at = _escape(path), _escape(mod_version)
            source = work / "mod/cache/download" / escaped / "@v" / f"{at}.ziphash"
            if source.read_text().strip() != checksum:
                raise NoticeError(f"{path} {mod_version}: source is not the one in {tool}")
            licences, files_ = module_texts(work / "mod" / f"{escaped}@{at}")
            names = " ".join(f"{f}={keep(data)}" for f, data in sorted(files_.items()))
            cells = (path, mod_version, checksum, ", ".join(licences), names)
            out.append("\t".join(cells))
        lists[root / "deploy/licenses" / f"{tool}-{version}" / "MODULES"] = "\n".join(out) + "\n"

    for name in wheel_pins(root):
        for lib in wheel_libraries(root, name).libraries:
            for _, text, url in lib.texts:
                data = old.get(text) or _fetch(url)
                if keep(data) + ".txt" != text:
                    raise NoticeError(f"{name}, {lib.name}: {url} is now {_text_name(data)}")

    for path_, content in lists.items():
        path_.write_text(content)
    shutil.rmtree(store, ignore_errors=True)
    store.mkdir()
    for name, data in texts.items():
        (store / name).write_bytes(data)
    check_texts(root)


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
        f"`{DOC_DIR}/third-party/texts/`",
        "both: the texts of the libraries inside those programs and inside the Python wheels, each "
        "stored once and named after its checksum; the `MODULES` file of each program and the "
        "`LIBRARIES` file of each wheel, in their folders, say which text belongs to which "
        "library",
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

Generated by `./dev notices` from `central/uv.lock`, `agent/go.mod`, `tools/nfs/go.mod`,
`tools/recover/go.mod`, `web/package-lock.json`, the tool versions pinned in `deploy/` and the
lists of `deploy/licenses/`. Do not edit by hand: a test
(`central/tests/test_third_party_notices.py`) fails when this file no longer matches them.

Ferryway itself is licensed under the GNU Affero General Public License v3 (`LICENSE`).

Where the licence texts are in the images:

| Path | Content |
| --- | --- |
""" + "".join(f"| {path} | {content} |\n" for path, content in _LOCATIONS)


_TOOL_LIBRARIES = (
    "restic, rclone and Docker Compose are Go programs, copied into the images as their projects "
    "release them; the libraries compiled into them are listed below. Caddy is not in either "
    "image: `compose.yaml` pulls its official image.\n\n"
    "The base image of the central also holds pip, whose licence and those of the packages inside "
    "it are in `/usr/local/lib/python3.13/site-packages/pip*/`; the licence of CPython is "
    "`/usr/local/lib/python3.13/LICENSE.txt`. **Not in that file**: the licences of the code of "
    "other projects inside CPython (Expat, libmpdec, HACL* and others), which its documentation "
    "lists at https://docs.python.org/3.13/license.html.\n"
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
        "no dev extra).\n",
        _table(python_rows(root, python_licence)),
        "## Native libraries inside the Python wheels (central)\n",
        "Libraries that `psycopg-binary` carries in `site-packages/psycopg_binary.libs/`, and "
        "`cryptography` and `argon2-cffi-bindings` in their extension modules, with the platform "
        "where the two image architectures differ. "
        f"`{DOC_DIR}/third-party/<package>-<version>/LIBRARIES` gives the "
        "files, where each version comes from and the texts. **Not listed one by one**: the "
        "Rust crates compiled into `cryptography` and `pydantic-core`; the SBOM in the "
        "`.dist-info/sboms/` folder of each names them with their licences, without the texts.\n",
        _table(wheel_library_rows(root)),
        "Acknowledgements asked for by the licences of Cyrus SASL and of parts of MIT Kerberos: "
        "This product includes software developed by Computing Services at Carnegie Mellon "
        "University (http://www.cmu.edu/computing/). This product includes software developed by "
        "the University of California, Berkeley and its contributors. This product includes "
        "software developed by the NetBSD Foundation, Inc. and its contributors.\n",
        "## Go modules (agent, ferryway-nfs, ferryway-recover)\n",
        "Every module required in `agent/go.mod`, `tools/nfs/go.mod` and `tools/recover/go.mod` "
        "(some, such as Windows-only ones, are not linked into the Linux binaries). "
        "`ferryway-recover` uses the standard library only.\n",
        _table(go_rows(root, go_licence)),
        "## Go libraries inside restic, rclone and Docker Compose\n",
        "Read from the released programs with `go version -m`, for both image architectures; the "
        "licences are those whose wording is in the module's licence files, code it copied "
        f"included. `{DOC_DIR}/third-party/<tool>-<version>/MODULES` gives the texts of each. The "
        "source of a module is at `https://proxy.golang.org/<module>/@v/<version>.zip` (a capital "
        "letter is written `!` and the small one). The GPL version 3 text that LGPL-3.0 refers to "
        "is `/usr/share/common-licenses/GPL-3` in the central image.\n",
        _table(bundled_rows(root)),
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
    parser.add_argument("--collect", type=Path, metavar="DIR")
    args = parser.parse_args(argv)
    root: Path = args.root
    target = root / NOTICES
    try:
        if args.collect:
            collect(root, args.collect)
            return 0
        check_texts(root)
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
