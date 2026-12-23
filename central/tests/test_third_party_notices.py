"""THIRD-PARTY-NOTICES.md matches the lock files, and the vendored licence texts the pins.

The generator is tools/notices/notices.py (``./dev notices``). Here the Go licences come from
the committed file (no Go module cache in the Python container), everything else is
recomputed: uv.lock with the installed package metadata, package-lock.json, the go.mod files
and the tool versions of deploy/. The libraries inside restic, rclone, Compose and the binary
wheels are read from the lists kept in deploy/licenses/ (``./dev notices-collect``).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import sys
from importlib import metadata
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
    dirs = {p.name for p in (ROOT / "deploy/licenses").iterdir()} - {"npm", "texts"}
    pinned = {f"{t}-{v}" for tools in pins.values() for t, v in tools.items()}
    pinned |= {f"{name}-{version}" for name, version in notices.wheel_pins(ROOT).items()}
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


VERSION_M = """\
/b/tool: go1.27.4
\tpath\texample.org/tool/cmd
\tmod\texample.org/tool\tv1.2.3+dirty\t
\tdep\texample.org/a\tv1.0.0\th1:aaa=
\tdep\texample.org/old\tv1.0.0
\t=>\texample.org/fork\tv1.0.1\th1:fff=
\tdep\texample.org/B/v2\tv2.0.0+incompatible\th1:bbb=
\tbuild\tGOARCH=amd64
\tbuild\t-tags=dep
"""


def test_module_list_of_a_go_program(notices: ModuleType) -> None:
    info = notices.parse_go_version_m(VERSION_M)
    assert info.go == "go1.27.4"
    assert (info.main, info.main_version) == ("example.org/tool", "v1.2.3+dirty")
    # A replaced module is the one it was replaced with: that code is in the binary.
    assert info.modules == {
        ("example.org/a", "v1.0.0"): "h1:aaa=",
        ("example.org/fork", "v1.0.1"): "h1:fff=",
        ("example.org/B/v2", "v2.0.0+incompatible"): "h1:bbb=",
    }
    devel = VERSION_M.replace("v1.2.3+dirty", "(devel)")
    assert notices.parse_go_version_m(devel).main_version == "(devel)"


@pytest.mark.parametrize(
    "broken",
    [
        "",
        "/b/tool: could not read Go build info: not a Go executable\n",
        VERSION_M.replace("\th1:aaa=", ""),  # no checksum: nothing to compare the source with
        VERSION_M.replace("\th1:fff=", ""),
        VERSION_M.replace("\tdep\t", "\tnew\t"),
        VERSION_M.split("\tdep\t")[0],  # no module at all
    ],
)
def test_unreadable_module_list_is_an_error(notices: ModuleType, broken: str) -> None:
    with pytest.raises(notices.NoticeError):
        notices.parse_go_version_m(broken)


def test_libraries_of_the_go_programs_are_listed(notices: ModuleType) -> None:
    committed = (ROOT / "THIRD-PARTY-NOTICES.md").read_text()
    pins = notices.tool_pins(ROOT)
    for image in ("central", "agent"):
        for tool, version in pins[image].items():
            modules = notices.program_modules(ROOT, tool, version)
            assert len(modules) > 50
            for m in modules:
                assert m.licences and m.texts
                assert f"| {m.path} | {m.version} | {', '.join(m.licences)} |" in committed
    assert "Not listed here yet" not in committed


def _copy_inputs(dst: Path) -> Path:
    shutil.copytree(ROOT / "deploy", dst / "deploy")
    (dst / "central").mkdir()
    shutil.copy(ROOT / "central/uv.lock", dst / "central/uv.lock")
    return dst


def _bump(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_a_new_version_without_its_libraries_is_stale(notices: ModuleType, tmp_path: Path) -> None:
    root = _copy_inputs(tmp_path)
    notices.bundled_rows(root)
    licences = root / "deploy/licenses"
    # Tool bumped, its folder only renamed: the module list is still that of the old version.
    _bump(root / "deploy/central/Dockerfile", "rclone/rclone:1.76.1", "rclone/rclone:9.9.9")
    with pytest.raises(notices.NoticeError, match=r"rclone.*9\.9\.9"):
        notices.bundled_rows(root)
    (licences / "rclone-1.76.1").rename(licences / "rclone-9.9.9")
    with pytest.raises(notices.NoticeError, match="notices-collect"):
        notices.bundled_rows(root)


def test_a_changed_wheel_is_stale(notices: ModuleType, tmp_path: Path) -> None:
    root = _copy_inputs(tmp_path)
    notices.wheel_library_rows(root)
    wheels = notices.wheel_libraries(ROOT, "psycopg-binary").wheels
    assert set(wheels) == {"linux/amd64", "linux/arm64"}
    # Same version, other file (a new build may bundle other libraries).
    _bump(root / "central/uv.lock", wheels["linux/arm64"], "0" * 64)
    with pytest.raises(notices.NoticeError, match="psycopg-binary"):
        notices.wheel_library_rows(root)


@pytest.mark.parametrize("damage", ["changed", "missing", "orphan"])
def test_text_store_is_checked(notices: ModuleType, tmp_path: Path, damage: str) -> None:
    root = _copy_inputs(tmp_path)
    notices.check_texts(root)
    store = root / "deploy/licenses/texts"
    first = sorted(store.iterdir())[0]
    if damage == "changed":
        first.write_bytes(first.read_bytes() + b"x")
    elif damage == "missing":
        first.unlink()
    else:
        (store / ("0" * 16 + ".txt")).write_text("unused")
    with pytest.raises(notices.NoticeError):
        notices.check_texts(root)


def test_libraries_inside_the_wheels_are_the_installed_ones(notices: ModuleType) -> None:
    """The wheels in this environment are those of the image (same lock, same platform tags)."""
    files = metadata.files("psycopg-binary") or []
    shipped = [
        re.fullmatch(r"(.+)-[0-9a-f]{8}(\.so\.\d+).*", f.name)
        for f in files
        if f.parts[0] == "psycopg_binary.libs"
    ]
    assert shipped and all(shipped)
    names = {m.group(1) + m.group(2) for m in shipped if m}
    entry = notices.wheel_libraries(ROOT, "psycopg-binary")
    for platform in entry.wheels:
        listed = [f for lib in entry.libraries if platform in lib.platforms for f in lib.files]
        assert sorted(listed) == sorted(names), platform

    # cryptography links OpenSSL statically and says which in its SBOM.
    sbom = next(f for f in metadata.files("cryptography") or [] if f.name == "sbom.json")
    components = json.loads(sbom.read_text())["components"]
    assert [(c["name"], c["version"]) for c in components] == [
        (lib.name.lower(), lib.version)
        for lib in notices.wheel_libraries(ROOT, "cryptography").libraries
    ]


def test_images_carry_the_library_texts(notices: ModuleType) -> None:
    doc = "/usr/share/doc/ferryway/third-party"
    central = (ROOT / "deploy/central/Dockerfile").read_text()
    agent = (ROOT / "deploy/agent/Dockerfile").read_text()
    for dockerfile in (central, agent):
        assert f"COPY deploy/licenses/texts {doc}/texts\n" in dockerfile
    pins = notices.wheel_pins(ROOT)
    assert set(pins) == {"argon2-cffi-bindings", "cryptography", "psycopg-binary"}
    for name, version in pins.items():
        folder = f"{name}-{version}"
        assert f"COPY deploy/licenses/{folder} {doc}/{folder}\n" in central


def test_licence_files_of_a_module(notices: ModuleType, tmp_path: Path) -> None:
    mit = "Permission is hereby granted, free of charge, to any person"
    bsd = "Redistribution and use in source and binary forms"
    for name, text in {
        "LICENSE_BSD-2.txt": bsd,
        "NOTICE": "Copyright someone",
        "THIRD_PARTY_LICENSES.txt": "a list",
        "copied/GO_LICENSE": bsd + " Neither the name of",
        "copied/COPYING_NOTES.md": mit,
        "testdata/LICENSE": "GNU GENERAL PUBLIC LICENSE Version 3",
        "license.go": "package a",
        "LICENSE.csv": "a,b",
        "README.md": mit,
    }.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    licences, texts = notices.module_texts(tmp_path)
    assert licences == ["BSD-2-Clause", "BSD-3-Clause", "MIT"]
    assert sorted(texts) == [
        "LICENSE_BSD-2.txt",
        "NOTICE",
        "THIRD_PARTY_LICENSES.txt",
        "copied/COPYING_NOTES.md",
        "copied/GO_LICENSE",
    ]
    (tmp_path / "copied/LICENSE").write_text("All rights reserved.")
    with pytest.raises(notices.NoticeError, match="not recognised"):
        notices.module_texts(tmp_path)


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


def test_licences_of_a_text_with_several(notices: ModuleType) -> None:
    mit = "Permission is hereby granted, free of charge, to any person"
    apache = "Apache License\n Version 2.0, January 2004"
    assert notices.licences_in(apache + "\n---\n" + mit) == ["Apache-2.0", "MIT"]
    lgpl = "GNU LESSER GENERAL PUBLIC LICENSE\n Version 3, 29 June 2007\n the GNU GPL"
    assert notices.licences_in(lgpl) == ["LGPL-3.0"]
    assert notices.licences_in("GNU GENERAL PUBLIC LICENSE\n Version 2, June 1991") == ["GPL-2.0"]
    assert notices.licences_in("GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3") == ["AGPL-3.0"]
    with pytest.raises(notices.NoticeError):
        notices.licences_in("All rights reserved.")
