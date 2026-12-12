"""Stage 9 check: classification of every row of Resolved 13, the rotation bit arithmetic (a
change of the number of subsets included), and the recorded state with the fake program."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import settings_store
from ferryway_central.db.models_destinations import Repository
from ferryway_central.db.models_maintenance import RepositoryCheckState
from ferryway_central.maintenance import check, forget
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance import settings as ms
from ferryway_central.maintenance import state as st
from tests.maintenance_fixtures import FakeAccess, World, make_world

NOW = datetime(2026, 12, 6, 5, 0, tzinfo=UTC)


def result(
    code: int, summary: dict[str, object] | None = None, *, timed_out: bool = False
) -> mr.Result:
    out = json.dumps({"message_type": "summary", **summary}).encode() if summary else b""
    return mr.Result(code, out, "Fatal: something at /srv/example.test/ferryway", timed_out)


@pytest.mark.parametrize(
    ("res", "outcome", "reason"),
    [
        (result(0, {"num_errors": 0, "broken_packs": None}), "passed", None),
        (result(1, {"num_errors": 2, "broken_packs": ["ab" * 32]}), "errors", "check_errors"),
        (result(10, {"num_errors": 1}), "errors", "repository_missing"),
        (result(12), "errors", "password_mismatch"),
        (result(11), "not_run", "locked"),
        (result(1), "errors", "check_aborted"),
        (result(2), "errors", "check_aborted"),
        (result(-1, timed_out=True), "not_run", "timeout"),
    ],
)
def test_classification(res: mr.Result, outcome: str, reason: str | None) -> None:
    verdict = check.classify(res, [])
    assert (verdict.outcome.value, verdict.reason) == (outcome, reason)


def test_broken_packs_are_bounded() -> None:
    verdict = check.classify(
        result(1, {"num_errors": 30, "broken_packs": [f"{i:064x}" for i in range(30)]}), []
    )
    assert verdict.num_errors == 30 and len(verdict.broken_packs) == check.MAX_BROKEN_PACKS


def test_rotation_bits() -> None:
    row = RepositoryCheckState(target="repository:x", check_subset_next=1, subsets_done=0)
    for n in range(1, 8):
        check.advance(row, n, 8, NOW)
        assert row.check_subset_next == n + 1
        assert check.subsets_in_cycle(row) == n
        assert row.last_full_read_at is None
    check.advance(row, 8, 8, NOW)
    assert (row.check_subset_next, row.subsets_done, row.last_full_read_at) == (1, 0, NOW)
    check.advance(row, 1, 8, NOW)
    later = NOW + timedelta(days=1)
    check.advance(row, None, 8, later)  # read all data
    assert (row.check_subset_next, row.subsets_done, row.last_full_read_at) == (1, 0, later)


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> World:
    return await make_world(session_factory, FakeAccess(tmp_path))


async def run_check(world: World, read_all: bool = False) -> st.StepResult:
    fake = world.runtime.maintenance_access
    ref = await forget.target_ref(world.runtime, world.repository_id)  # type: ignore[arg-type]
    assert ref is not None
    async with fake.repository(world.repository_id) as cmd:
        return await check.check_target(
            world.runtime,  # type: ignore[arg-type]
            ref,
            cmd,
            now=NOW,
            read_all=read_all,
            timeout=60,
        )


async def state(world: World) -> tuple[RepositoryCheckState, Repository]:
    async with world.sessions() as db:
        row = await db.get(RepositoryCheckState, st.repository_target(world.repository_id))
        repo = await db.get(Repository, world.repository_id)
    assert row is not None and repo is not None
    return row, repo


async def test_errors_stay_on_the_subset_and_mark_to_verify(world: World) -> None:
    fake: FakeAccess = world.runtime.maintenance_access
    assert (await run_check(world)).outcome == "passed"
    row, repo = await state(world)
    assert row.check_subset_next == 2 and repo.status == "ready"
    fake.write(world.repository_id, {"snapshots": [], "check": {"num_errors": 1}})
    res = await run_check(world)
    assert (res.outcome, res.reason) == ("errors", "check_errors")
    row, repo = await state(world)
    assert row.check_subset_next == 2 and repo.status == "check_failed"
    assert repo.last_check_result is not None and repo.last_check_result["ok"] is False
    calls = fake.state(world.repository_id)["calls"]
    assert ["check", "--json", "--read-data-subset=2/8"] in calls
    fake.write(world.repository_id, {"snapshots": []})
    assert (await run_check(world)).outcome == "passed"
    row, repo = await state(world)
    assert row.check_subset_next == 3 and repo.status == "ready"
    assert world.runtime.maintenance_alerts.names() == [
        "integrity_check_passed",
        "integrity_check_failed",
        "integrity_check_passed",
    ]


async def test_probe_failure_is_not_run(world: World) -> None:
    fake: FakeAccess = world.runtime.maintenance_access
    fake.write(world.repository_id, {"snapshots": [], "exit": {"cat": [1]}})
    res = await run_check(world)
    assert (res.outcome, res.reason) == ("not_run", "unreachable")
    row, repo = await state(world)
    assert row.last_check_at is None and repo.status == "ready"
    assert "check" not in [c[0] for c in fake.state(world.repository_id)["calls"]]
    fake.write(world.repository_id, {"snapshots": [], "exit": {"cat": [12]}})
    res = await run_check(world)
    assert (res.outcome, res.reason) == ("errors", "password_mismatch")
    _row, repo = await state(world)
    assert repo.status == "password_mismatch"


async def test_stale_lock_is_removed_once(world: World) -> None:
    fake: FakeAccess = world.runtime.maintenance_access
    fake.write(world.repository_id, {"snapshots": [], "exit": {"check": [11]}})
    assert (await run_check(world)).outcome == "passed"
    commands = [c[0] for c in fake.state(world.repository_id)["calls"]]
    assert commands == ["cat", "check", "unlock", "check"]
    fake.write(world.repository_id, {"snapshots": [], "exit": {"check": [11, 11]}})
    res = await run_check(world)
    assert (res.outcome, res.reason) == ("not_run", "locked")


async def test_a_stale_lock_does_not_make_the_probe_fail(world: World) -> None:
    # A prune killed mid-run leaves an exclusive lock: "cat config" without --no-lock exits 11
    # (restic 0.20.0, checked in restic/restic:0.20.0). The probe reads without a lock, and the
    # check itself clears the stale lock and runs again.
    fake: FakeAccess = world.runtime.maintenance_access
    fake.write(world.repository_id, {"snapshots": [], "locked": True})
    assert (await run_check(world)).outcome == "passed"
    calls = fake.state(world.repository_id)["calls"]
    assert calls[0][:2] == ["cat", "config"] and "--no-lock" in calls[0]
    assert [c[0] for c in calls] == ["cat", "check", "unlock", "check"]


async def test_changing_the_number_of_subsets_restarts_the_cycle(world: World) -> None:
    for _ in range(3):
        await run_check(world)
    row, _repo = await state(world)
    assert row.check_subset_next == 4
    async with world.sessions() as db:
        await settings_store.set_value(db, ms.CHECK_SUBSETS, 4)
        await db.commit()
    await run_check(world)
    row, _repo = await state(world)
    assert row.check_subset_next == 2 and check.subsets_in_cycle(row) == 1
    calls = world.runtime.maintenance_access.state(world.repository_id)["calls"]
    assert ["check", "--json", "--read-data-subset=1/4"] in calls


async def test_read_all_data(world: World) -> None:
    res = await run_check(world, read_all=True)
    assert res.outcome == "passed"
    row, _repo = await state(world)
    assert row.last_full_read_at == NOW
    calls = world.runtime.maintenance_access.state(world.repository_id)["calls"]
    assert ["check", "--json", "--read-data"] in calls
