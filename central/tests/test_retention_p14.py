"""Acceptance test P14 on real repositories: after 8 simulated months, the copies expected
from 7 daily, 4 weekly and 6 monthly remain (stage 9 design, "P14").

Time zone Europe/Rome, default policy, a controlled clock. Each day one round at 02:30 local
writes a real data snapshot and a real metadata snapshot (``restic backup --stdin --time``,
host = the node's id, stage 6 tags) and records the operation and the copy. Every Sunday at
05:00 local, and once at the final ``now``, a real maintenance pass runs forget, prune and
check on both repositories. The daily after-round forget is not repeated here (one restic
process per day and stack); ``test_maintenance_forget.test_daily_application_equals_one_plan``
shows that applying the plan daily or weekly ends with the same copies.

Range 2026-04-01 to 2026-11-29 (243 days), crossing the end of daylight saving time (25 Oct:
02:30 happens twice and runs once). Stack A is the baseline; stack B skips two days, has manual,
incomplete, pinned and pre-restore copies and one unknown snapshot.
"""

import json
import subprocess
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import settings_store
from ferryway_central.db.models import Operation
from ferryway_central.db.models_maintenance import MaintenancePass, UnknownSnapshot
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy
from ferryway_central.ids import uuid7
from ferryway_central.maintenance import check, forget
from ferryway_central.maintenance.service import MaintenanceService
from tests.helpers import install_clock
from tests.maintenance_fixtures import (
    PASSWORD,
    RESTIC,
    LocalAccess,
    add_stack,
    drain,
    make_world,
)

pytestmark = [
    pytest.mark.skipif(not RESTIC, reason="restic not available (./dev py-test-restic)"),
    pytest.mark.slow,
]

ROME = ZoneInfo("Europe/Rome")
FIRST = date(2026, 4, 1)
LAST = date(2026, 11, 29)
FINAL_NOW = datetime(2026, 11, 29, 12, 0, tzinfo=ROME)

EXPECTED_A = {
    *(f"2026-11-{d:02d} 02:30 scheduled" for d in range(23, 30)),
    "2026-11-22 02:30 scheduled",
    "2026-11-15 02:30 scheduled",
    "2026-11-08 02:30 scheduled",
    "2026-10-31 02:30 scheduled",
    "2026-09-30 02:30 scheduled",
    "2026-08-31 02:30 scheduled",
    "2026-07-31 02:30 scheduled",
    "2026-06-30 02:30 scheduled",
}
EXPECTED_B = {
    "2026-11-29 02:30 scheduled",  # most recent (incomplete)
    "2026-11-29 01:15 manual",  # daily, weekly W48, monthly 2026-11, last successful
    "2026-11-28 02:30 scheduled",
    "2026-11-27 18:00 manual",
    "2026-11-26 02:30 scheduled",
    "2026-11-23 02:30 scheduled",
    "2026-11-22 02:30 scheduled",  # daily and W47
    "2026-11-21 02:30 scheduled",
    "2026-11-20 10:00 pre_restore",
    "2026-11-15 02:30 scheduled",
    "2026-11-08 02:30 scheduled",
    "2026-10-31 02:30 scheduled",
    "2026-09-30 02:30 scheduled",
    "2026-08-31 02:30 scheduled",
    "2026-07-31 02:30 scheduled",
    "2026-06-30 02:30 scheduled",
    "2026-04-15 02:30 scheduled",  # pinned
}


def restic(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    assert RESTIC is not None
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp",  # noqa: S108 - restic needs a HOME; --no-cache keeps it unused
        "RESTIC_PASSWORD": PASSWORD,
        "TZ": "UTC",
    }
    proc = subprocess.run(  # noqa: S603 - test helper, fixed program
        [RESTIC, "-r", str(repo), "--no-cache", *args],
        env=env,
        input=stdin,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-300:]
    return proc.stdout.decode()


def write_snapshot(repo: Path, at: datetime, content: bytes, tags: list[str], host: str) -> str:
    out = restic(
        repo,
        "backup",
        "--stdin",
        "--stdin-filename",
        "data",
        "--json",
        "--quiet",
        "--host",
        host,
        "--time",
        at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
        *[a for t in tags for a in ("--tag", t)],
        stdin=content,
    )
    for line in reversed(out.splitlines()):
        item = json.loads(line)
        if item.get("message_type") == "summary":
            return str(item["snapshot_id"])
    raise AssertionError("restic reported no snapshot")


def local(day: date, hh: int, mm: int) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=ROME)  # fold=0: the first 02:30


def label(copy: BackupCopy) -> str:
    assert copy.snapshot_time is not None
    return f"{copy.snapshot_time.astimezone(ROME):%Y-%m-%d %H:%M} {copy.kind}"


async def test_p14_eight_months(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clk = install_clock(monkeypatch)
    access = LocalAccess(tmp_path)
    world = await make_world(session_factory, access, stack_name="stack-a")
    stack_b, repo_b = await add_stack(world, "stack-b")
    stacks = {"A": (world.stack_id, world.repository_id), "B": (stack_b, repo_b)}
    for _stack, repo in stacks.values():
        restic(access.path(repo), "init")
    async with session_factory() as db:
        await settings_store.set_value(db, settings_store.TIMEZONE, "Europe/Rome")
        await db.commit()
    host = str(world.node_id)
    svc = MaintenanceService(world.runtime)  # type: ignore[arg-type]

    async def copy(
        name: str, at: datetime, kind: str, *, complete: bool = True, pinned: bool = False
    ) -> None:
        stack_id, repo = stacks[name]
        op_id = uuid7()
        tags = [f"fw-stack={stack_id}", f"fw-op={op_id}"]
        stamp = at.isoformat().encode()
        path = access.path(repo)
        data = write_snapshot(path, at, b"data " + stamp, [*tags, "fw-kind=data"], host)
        meta = write_snapshot(path, at, b"meta " + stamp, [*tags, "fw-kind=meta"], host)
        async with session_factory() as db:
            db.add(
                Operation(
                    id=op_id,
                    type="backup",
                    node_id=world.node_id,
                    stack_id=stack_id,
                    status="succeeded",
                    requested_by="system",
                    deadline_at=at,
                    created_at=at - timedelta(minutes=1),
                    sent_at=at - timedelta(minutes=1),
                    started_at=at - timedelta(seconds=30),
                    finished_at=at + timedelta(minutes=1),
                    repository_id=repo,
                    copy_kind=kind,
                )
            )
            await db.flush()
            db.add(
                BackupCopy(
                    stack_id=stack_id,
                    repository_id=repo,
                    operation_id=op_id,
                    node_id=world.node_id,
                    kind=kind,
                    data_snapshot_id=data,
                    meta_snapshot_id=meta,
                    snapshot_time=at,
                    complete=complete,
                    unreadable_count=0 if complete else 1,
                    status="ok",
                    pinned=pinned,
                    created_at=at + timedelta(minutes=1),
                )
            )
            await db.commit()

    async def maintenance_pass(at: datetime) -> None:
        clk.now = at.astimezone(UTC)
        await svc.run_now("system")
        await drain(svc)

    events: list[tuple[datetime, str, dict[str, Any]]] = []
    day = FIRST
    while day <= LAST:
        events.append((local(day, 2, 30), "copy", {"name": "A", "kind": "scheduled"}))
        if day not in (date(2026, 11, 24), date(2026, 11, 25)):
            events.append(
                (
                    local(day, 2, 30),
                    "copy",
                    {
                        "name": "B",
                        "kind": "scheduled",
                        "complete": day != LAST,
                        "pinned": day == date(2026, 4, 15),
                    },
                )
            )
        if day.weekday() == 6:
            events.append((local(day, 5, 0), "pass", {}))
        day += timedelta(days=1)
    events += [
        (local(date(2026, 11, 27), 18, 0), "copy", {"name": "B", "kind": "manual"}),
        (local(date(2026, 11, 29), 1, 15), "copy", {"name": "B", "kind": "manual"}),
        (local(date(2026, 11, 20), 10, 0), "copy", {"name": "B", "kind": "pre_restore"}),
        (local(date(2026, 11, 10), 10, 0), "copy", {"name": "B", "kind": "pre_restore"}),
        (local(date(2026, 5, 5), 3, 0), "unknown", {}),
        (FINAL_NOW, "pass", {}),
    ]
    events.sort(key=lambda e: (e[0].astimezone(UTC), e[1]))
    unknown_id = ""
    for at, kind, payload in events:
        if kind == "copy":
            await copy(
                payload["name"],
                at,
                payload["kind"],
                complete=payload.get("complete", True),
                pinned=payload.get("pinned", False),
            )
        elif kind == "unknown":
            unknown_id = write_snapshot(
                access.path(repo_b),
                at,
                b"not ours",
                [f"fw-stack={stack_b}", f"fw-op={uuid7()}", "fw-kind=data"],
                host,
            )
        else:
            await maintenance_pass(at)

    async with session_factory() as db:
        rows = list(await db.scalars(select(BackupCopy)))
        passes = list(await db.scalars(select(MaintenancePass)))
        unknown = list(await db.scalars(select(UnknownSnapshot)))
    live = {
        name: {label(c) for c in rows if c.stack_id == stack_id and c.status in LIVE_COPY_STATES}
        for name, (stack_id, _repo) in stacks.items()
    }
    assert live["A"] == EXPECTED_A
    assert live["B"] == EXPECTED_B
    forgotten = {
        name: sum(1 for c in rows if c.stack_id == sid and c.status == "forgotten")
        for name, (sid, _r) in stacks.items()
    }
    assert forgotten == {"A": 228, "B": 228}
    for name, (stack_id, repo) in stacks.items():
        listed = {s["id"] for s in json.loads(restic(access.path(repo), "snapshots", "--json"))}
        expected = {
            i
            for c in rows
            if c.stack_id == stack_id and c.status in LIVE_COPY_STATES
            for i in (c.data_snapshot_id, c.meta_snapshot_id)
        }
        if name == "B":
            expected.add(unknown_id)
        assert listed == expected
    assert [(u.snapshot_id, u.acknowledged_at, u.gone_at) for u in unknown] == [
        (unknown_id, None, None)
    ]
    assert world.runtime.maintenance_alerts.names().count("unknown_copy") == 1
    assert len(passes) == 36
    assert all(p.state == "done" and p.failed == 0 and p.skipped == 0 for p in passes)
    for _stack, repo in stacks.values():
        ref = await forget.target_ref(world.runtime, repo)  # type: ignore[arg-type]
        assert ref is not None
        async with access.repository(repo) as cmd:
            res = await check.check_target(
                world.runtime,  # type: ignore[arg-type]
                ref,
                cmd,
                now=FINAL_NOW,
                read_all=True,
                timeout=600,
            )
        assert res.outcome == "passed"
