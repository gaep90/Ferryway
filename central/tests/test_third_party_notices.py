"""THIRD-PARTY-NOTICES.md matches the lock files, and the vendored licence texts the pins.

The generator is tools/notices/notices.py (``./dev notices``). Here the Go licences come from
the committed file (no Go module cache in the Python container), everything else is
recomputed: uv.lock with the installed package metadata, package-lock.json, the go.mod files
and the tool versions of deploy/.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _generator() -> ModuleType:
    path = ROOT / "tools/notices/notices.py"
    spec = importlib.util.spec_from_file_location("ferryway_notices", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up while building Row
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def notices() -> ModuleType:
    return _generator()


def test_notices_file_is_current(notices: ModuleType) -> None:
    committed = (ROOT / "THIRD-PARTY-NOTICES.md").read_text()
    expected = notices.render(ROOT, notices.go_licences_from(committed))
    assert committed == expected, "THIRD-PARTY-NOTICES.md is stale: run ./dev notices"


def test_every_python_runtime_package_is_listed(notices: ModuleType) -> None:
    committed = (ROOT / "THIRD-PARTY-NOTICES.md").read_text()
    packages = notices.python_packages(ROOT)
    # The closure reaches past the direct dependencies and leaves the dev extra out.
    names = {name for name, _ in packages}
    assert {"fastapi", "starlette", "psycopg-binary", "greenlet"} <= names
    assert not names & {"pytest", "ruff", "mypy", "pytest-xdist"}
    for name, version in packages:
        assert f"| {name} | {version} |" in committed


def test_fonts_are_listed_with_their_licence(notices: ModuleType) -> None:
    rows = {r.component: r for r in notices.npm_rows(ROOT)}
    for font in ("@fontsource-variable/inter", "@fontsource-variable/space-grotesk"):
        assert rows[font].licence == "OFL-1.1"
    # Dev-only packages stay out, unless their output is in the bundle.
    assert "vitest" not in rows and "typescript" not in rows
    assert "tailwindcss" in rows


def test_vendored_licences_match_the_pinned_tools(notices: ModuleType) -> None:
    pins = notices.tool_pins(ROOT)
    for tools in pins.values():
        for tool, version in tools.items():
            licence, files = notices.vendored_licence(ROOT, tool, version)
            assert licence and files
            source = (ROOT / "deploy/licenses" / f"{tool}-{version}/SOURCE").read_text()
            # Fetched from the upstream repository at the release tag.
            tag = re.escape(f"v{version}")
            for f in files:
                assert re.search(rf"source: https://github\.com/\S+/blob/{tag}/{f}\n", source)
                # The text is the one fetched (SHA-256 recorded under its file line).
                digest = hashlib.sha256(
                    (ROOT / "deploy/licenses" / f"{tool}-{version}" / f).read_bytes()
                ).hexdigest()
                assert re.search(rf"file: {re.escape(f)}\n(  .*\n)*?  sha256: {digest}\n", source)
    dirs = {p.name for p in (ROOT / "deploy/licenses").iterdir()} - {"npm"}
    pinned = {f"{t}-{v}" for tools in pins.values() for t, v in tools.items()}
    assert dirs == pinned, "deploy/licenses/ holds texts of versions no longer pinned"
    # Each image copies the texts of the programs it holds, at the pinned version.
    for image in ("central", "agent"):
        dockerfile = (ROOT / f"deploy/{image}/Dockerfile").read_text()
        for tool, version in pins[image].items():
            assert (
                f"COPY deploy/licenses/{tool}-{version} "
                f"/usr/share/doc/ferryway/third-party/{tool}-{version}\n"
            ) in dockerfile
        assert "COPY LICENSE THIRD-PARTY-NOTICES.md /usr/share/doc/ferryway/\n" in dockerfile


def test_npm_texts_kept_here_match_the_lock(notices: ModuleType) -> None:
    """Texts of packages that publish none (``web-licences.mjs`` stops the build without)."""
    base = ROOT / "deploy/licenses/npm"
    locked = {f"{r.component}@{r.version}" for r in notices.npm_rows(ROOT)}
    sources = list(base.rglob("SOURCE"))
    assert sources
    for source in sources:
        package = str(source.parent.relative_to(base))
        assert package in locked, f"{package} is no longer in package-lock.json"
        digest = hashlib.sha256((source.parent / "LICENSE").read_bytes()).hexdigest()
        tag = re.escape("v" + package.rsplit("@", 1)[1])
        text = source.read_text()
        assert re.search(rf"source: https://github\.com/\S+/blob/{tag}/LICENSE\n", text)
        assert f"  sha256: {digest}\n" in text


def test_the_libraries_inside_the_go_programs_are_declared_as_missing() -> None:
    assert (
        "**Not listed here yet**: the Go libraries" in (ROOT / "THIRD-PARTY-NOTICES.md").read_text()
    )


def test_licence_classifier(notices: ModuleType) -> None:
    assert notices.classify_licence("Apache License\n Version 2.0, January 2004") == "Apache-2.0"
    assert notices.classify_licence("Permission is hereby granted, free of charge, to") == "MIT"
    assert (
        notices.classify_licence(
            "Permission to use, copy, modify, and distribute this software for any\n"
            "purpose with or without fee is hereby granted"
        )
        == "ISC"
    )
    bsd = "Redistribution and use in source and binary forms, with or without modification"
    assert notices.classify_licence(bsd) == "BSD-2-Clause"
    assert notices.classify_licence(bsd + " Neither the name of") == "BSD-3-Clause"
    with pytest.raises(notices.NoticeError):
        notices.classify_licence("All rights reserved.")
