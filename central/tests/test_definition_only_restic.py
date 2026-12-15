"""The empty data snapshot of a definition-only copy (owner decision of 11 Dec) with real
restic 0.20.0 on a local repository (``./dev py-test-restic``): written with the agent's tags
and host, empty, found again by its operation tag. Every value is invented."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from ferryway_central.backup import manifest, metadata
from ferryway_central.restic import ResticProcess
from tests.maintenance_fixtures import PASSWORD, RESTIC

pytestmark = pytest.mark.skipif(not RESTIC, reason="restic not available (./dev py-test-restic)")

NODE = "01930000-0000-7000-8000-0000000000b1"
STACK = UUID("01930000-0000-7000-8000-0000000000c1")
OP = "01930000-0000-7000-8000-0000000000e1"
REPO = UUID("01930000-0000-7000-8000-0000000000a1")


class Storage:
    def __init__(self, process: ResticProcess) -> None:
        self.process = process

    def restic(self, repository_id: UUID) -> ResticProcess:
        assert repository_id == REPO
        return self.process


async def test_empty_data_snapshot(tmp_path: Path) -> None:
    assert RESTIC is not None
    repo = tmp_path / "repo"
    env = {"RESTIC_PASSWORD": PASSWORD}
    subprocess.run(  # noqa: S603 - test helper, fixed program
        [RESTIC, "-r", str(repo), "init"],
        env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", **env},  # noqa: S108
        capture_output=True,
        check=True,
    )
    process = ResticProcess(str(repo), env, program=RESTIC, extra_args=("--no-cache",))
    tree = tmp_path / "ferryway"
    tree.mkdir()
    (tree / "leftover.json").write_text("{}", encoding="utf-8")  # a tree left by a crash
    runtime: Any = SimpleNamespace(
        backup_storage=Storage(process), settings=SimpleNamespace(metadata_dir=tree)
    )
    first = await metadata.write_empty_data(runtime, REPO, host=NODE, stack_id=STACK, op_tag=OP)
    snapshot_id = str(first["snapshot_id"])
    assert len(snapshot_id) == 64 and not first.get("reused")
    (snap,) = await process.snapshots([f"fw-op={OP}", "fw-kind=data"])
    assert snap["id"] == snapshot_id and snap["hostname"] == NODE
    assert sorted(snap["tags"]) == sorted(
        [f"fw-stack={STACK}", f"fw-op={OP}", "fw-kind=data", f"fw-node={NODE}"]
    )
    nodes = await process.ls(snapshot_id)
    assert nodes and all(n["type"] == "dir" for n in nodes)  # the leftover file is gone
    assert manifest.count_items([], [], nodes) == []
    # The next attempt of the same operation (after a crash) reuses it.
    again = await metadata.write_empty_data(runtime, REPO, host=NODE, stack_id=STACK, op_tag=OP)
    assert again == {"snapshot_id": snapshot_id, "reused": True}
    assert len(await process.snapshots([])) == 1
