"""Browsing a copy (phase 3) with the real restic 0.20.0 (``./dev py-test-restic``): folders,
files and zips, odd names, what stays out of reach, a pack that is gone, tickets and the
refusal during maintenance. Every value is invented."""

import io
import zipfile
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from ferryway_central.browse import service as browse
from ferryway_central.browse.service import Item, allowed
from ferryway_central.db.models import AuditEntry
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.destinations.locks import LOCKS
from tests.agents import add_node
from tests.destinations_fixtures import (
    Env,
    add_stack,
    central,
    create_destination,
    local_form,
    ready_repository,
)
from tests.helpers import Clock, install_clock, step_up
from tests.test_destination_change import TwoPasswordAccess, needs_restic
from tests.test_destination_change_api import a_copy

ROOT = "/data/volumes/example_data"
CANARY = "test-only-definition-canary"


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


def test_only_items_are_reachable() -> None:
    items = [Item("volume", "example_data", ROOT), Item("bind", "/srv/a", "/data/binds/srv/a")]
    assert allowed(ROOT, items) and allowed(f"{ROOT}/x/y", items)
    assert allowed("/data/binds/srv/a/b", items)
    for path in (
        "/",
        "/data",
        "/data/volumes",
        "/data/volumes/example_data2",
        f"{ROOT}/../other",
        f"{ROOT}/",
        f"{ROOT}//x",
        f"/{ROOT}",
        "data/volumes/example_data",
        f"{ROOT}/x\x00",
        "/data/binds/srv",
    ):
        assert not allowed(path, items), path


class Opened:
    """A copy with real snapshots: a volume, a bind of one file, and the metadata snapshot."""

    def __init__(self, env: Env, tmp_path: Path) -> None:
        self.env = env
        self.access = TwoPasswordAccess(tmp_path / "restic")
        env.runtime.maintenance_access = self.access
        dest = create_destination(env, local_form(env.work / "nas"))
        node = add_node(env.client, env.agent, env.c, env.admin)
        stack = add_stack(env, node.node_id)
        self.repo = ready_repository(env, stack, dest["id"])
        self.access.run(self.repo, "init")
        self.data = self._snapshot(tmp_path)
        meta = self.access.run(
            self.repo, "backup", "--stdin", "--stdin-filename", "meta.json", stdin=CANARY.encode()
        )
        assert meta
        self.meta = next(s["id"] for s in self.access.snapshots(self.repo) if s["id"] != self.data)
        self.copy = a_copy(env, stack, self.repo, self.data, self.meta)
        env.call(self._manifest, env.runtime)

    def _snapshot(self, tmp_path: Path) -> str:
        """restic keeps the absolute paths it reads: the folder below stands for the node's."""
        self.base = tmp_path / "content"
        volume = self.base / "data/volumes/example_data"
        (volume / "folder").mkdir(parents=True)
        (volume / "a b.txt").write_bytes(b"hello")
        (volume / "new\nline").write_bytes(b"n")
        (volume / "empty").write_bytes(b"")
        (volume / "folder/big.bin").write_bytes(bytes(range(256)) * 4000)
        (volume / "link").symlink_to("/etc/passwd")
        self.access.run(self.repo, "backup", str(self.base))
        (snap,) = self.access.snapshots(self.repo)
        found: str = snap["id"]
        return found

    async def _manifest(self, runtime: Any) -> None:
        async with runtime.session_factory() as db:
            copy = await db.get(BackupCopy, self.copy)
            copy.manifest = {
                "items": [{"kind": "volume", "name": "example_data", "regular_files": 4}]
            }
            await db.commit()

    @property
    def root(self) -> str:
        return f"{self.base}{ROOT}"

    def open(self) -> Any:
        return self.env.client.post(
            f"/api/v1/copies/{self.copy}/browse",
            headers=step_up(self.env.c, self.env.admin.secret),
        )

    def get(self, what: str, ticket: str, path: str) -> Any:
        return self.env.client.get(
            f"/api/v1/copies/{self.copy}/{what}", params={"ticket": ticket, "path": path}
        )


@pytest.fixture
def opened(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Opened:
    # The test's folder stands for the node's "/data": the prefix of every path.
    monkeypatch.setattr(browse, "VOLUMES", f"{tmp_path}/content/data/volumes/")
    return Opened(env, tmp_path)


@needs_restic
def test_folders_files_and_zip(opened: Opened) -> None:
    o = opened
    assert o.env.client.post(f"/api/v1/copies/{o.copy}/browse").status_code == 403
    r = o.open()
    assert r.status_code == 200, r.text
    ticket = r.json()["ticket"]
    assert [(i["kind"], i["name"], i["path"]) for i in r.json()["items"]] == [
        ("volume", "example_data", o.root)
    ]
    out = o.get("files", ticket, o.root).json()
    assert [(e["name"], e["kind"], e["size"]) for e in out["entries"]] == [
        ("folder", "dir", None),
        ("a b.txt", "file", 5),
        ("empty", "file", 0),
        ("link", "symlink", None),
        ("new\nline", "file", 1),
    ]
    assert out["truncated"] is False
    r = o.get("download", ticket, f"{o.root}/a b.txt")
    assert (r.status_code, r.content, r.headers["content-length"]) == (200, b"hello", "5")
    assert r.headers["content-type"] == "application/octet-stream"
    assert 'filename="a b.txt"' in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"
    r = o.get("download", ticket, f"{o.root}/new\nline")
    assert r.content == b"n" and "new%0Aline" in r.headers["content-disposition"]
    assert o.get("download", ticket, f"{o.root}/empty").content == b""
    big = o.get("download", ticket, f"{o.root}/folder/big.bin")
    assert big.content == bytes(range(256)) * 4000
    r = o.get("download", ticket, f"{o.root}/folder")
    assert 'filename="folder.zip"' in r.headers["content-disposition"]
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert any(n.endswith("folder/big.bin") for n in names)
    assert not LOCKS.has_writers(o.repo)

    async def recorded(runtime: Any) -> list[str]:
        async with runtime.session_factory() as db:
            rows = await db.scalars(select(AuditEntry).where(AuditEntry.action == "copy.download"))
            return [a.detail["path"] for a in rows]

    assert f"{o.root}/a b.txt" in o.env.call(recorded, o.env.runtime)


@needs_restic
def test_refusals(opened: Opened, monkeypatch: pytest.MonkeyPatch) -> None:
    o = opened
    ticket = o.open().json()["ticket"]
    for path in ("/", "/meta.json", str(o.base), f"{o.root}/../../..", f"{o.root}/nope/x"):
        for what in ("files", "download"):
            r = o.get(what, ticket, path)
            assert (r.status_code, r.json()["code"]) == (404, "not_found"), (what, path)
            assert CANARY not in r.text
    r = o.get("download", ticket, f"{o.root}/link")
    assert (r.status_code, r.json()["code"]) == (409, "not_downloadable")
    # A ticket is for one user and one copy, and ends.
    browser = o.env.runtime.copy_browser
    assert browser is not None
    for bad in ("wrong", browser.issue(uuid4(), o.copy), browser.issue(UUID(int=1), uuid4())):
        r = o.get("files", bad, o.root)
        assert (r.status_code, r.json()["code"]) == (403, "browse_expired")
    browser._tickets[ticket].used -= timedelta(minutes=16)
    assert o.get("files", ticket, o.root).status_code == 403
    ticket = o.open().json()["ticket"]
    LOCKS.mark(o.repo)
    try:
        r = o.get("files", ticket, o.root)
        assert (r.status_code, r.json()["code"]) == (409, "repository_busy")
    finally:
        LOCKS.release(o.repo)
    monkeypatch.setattr(browse, "MAX_DOWNLOADS", 0)
    r = o.get("download", ticket, f"{o.root}/empty")
    assert (r.status_code, r.json()["code"]) == (409, "downloads_busy")
    monkeypatch.setattr(browse, "MAX_ENTRIES", 2)
    out = o.get("files", ticket, o.root).json()
    assert len(out["entries"]) == 2 and out["truncated"] is True


@needs_restic
def test_a_download_that_restic_cannot_finish_never_ends_well(opened: Opened) -> None:
    o = opened
    ticket = o.open().json()["ticket"]
    packs = sorted((o.access.path(o.repo) / "data").rglob("*"), key=lambda p: p.stat().st_size)
    packs[-1].chmod(0o600)
    packs[-1].unlink()
    try:
        r = o.get("download", ticket, f"{o.root}/folder/big.bin")
    except browse.CutError:
        pass
    else:
        assert (r.status_code, r.json()["code"]) == (409, "source_unreachable")
    assert not LOCKS.has_writers(o.repo)
    browser = o.env.runtime.copy_browser
    assert browser is not None and browser._downloads == 0
