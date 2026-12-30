"""The destination change through the API (owner decision of 11 Dec): a stack with copies
needs a choice; "keep" leaves the copies listed and restorable on the old destination and
blocks its removal; "move" needs the admin role, a step-up code and the stack name. With real
rclone and restic (``./dev py-test-restic``) a move runs end to end through the central's own
rclone remotes: two local destinations, two derived passwords. The copies a "keep" left
behind are deleted by hand (owner decision of 15 Dec), the protected newest one too, after
which the old destination can be removed."""

import json
import os
import subprocess
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.api.maintenance import _stack_repositories as stack_repositories
from ferryway_central.clock import utcnow
from ferryway_central.db.models import AuditEntry, Operation
from ferryway_central.db.models_destinations import Destination, Repository, RepositoryStatus
from ferryway_central.db.models_operations import BackupCopy, ResourceLock
from ferryway_central.db.models_restore import Restore
from ferryway_central.db.models_schedules import Schedule, ScheduleItem, ScheduleScope
from tests.agents import add_node
from tests.destinations_fixtures import (
    Env,
    _add,
    add_stack,
    central,
    create_destination,
    link_stack,
    local_form,
    ready_repository,
)
from tests.helpers import Clock, install_clock, session_of, step_up

RESTIC = os.environ.get("FERRYWAY_TEST_RESTIC")
RCLONE = os.environ.get("FERRYWAY_TEST_RCLONE")


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


def a_copy(env: Env, stack_id: UUID, repository_id: UUID, data: str, meta: str | None) -> UUID:
    op = Operation(
        type="backup",
        node_id=None,
        stack_id=stack_id,
        status="succeeded",
        requested_by="system",
        deadline_at=utcnow(),
        repository_id=repository_id,
        finished_at=utcnow(),
    )
    copy = BackupCopy(
        stack_id=stack_id,
        repository_id=repository_id,
        operation_id=op.id,
        kind="manual",
        data_snapshot_id=data,
        meta_snapshot_id=meta,
        snapshot_time=utcnow() - timedelta(hours=1),
        status="ok",
    )
    env.call(_add, env.runtime, op, copy)
    return copy.id


async def _get(runtime: Any, model: Any, key: UUID) -> Any:
    async with runtime.session_factory() as db:
        return await db.get(model, key)


async def _apply_targets(runtime: Any, stack_id: UUID) -> list[UUID]:
    async with runtime.session_factory() as db:
        return await stack_repositories(db, stack_id)


async def _drop_copy(runtime: Any, copy_id: UUID) -> None:
    async with runtime.session_factory() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        copy.status = "forgotten"
        await db.commit()


def test_keep_leaves_the_copies_where_they_are(env: Env) -> None:
    old = create_destination(env, local_form(env.work / "nas"))
    new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    repo_id = ready_repository(env, stack_id, old["id"])
    copy_id = a_copy(env, stack_id, repo_id, "a" * 64, "b" * 64)
    url = f"/api/v1/stacks/{stack_id}/destination"
    out = env.client.get(url).json()
    assert out["destination_name"] == "nas-example" and out["copies"] == 1
    # A choice is needed.
    r = env.client.put(url, json={"destination_id": new["id"]})
    assert r.status_code == 409 and r.json()["code"] == "stack_has_copies"
    r = env.client.put(url, json={"destination_id": new["id"], "keep_copies": True})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["destination_name"] == "nas-2" and out["copies"] == 0
    assert out["kept_elsewhere"] == [
        {
            "destination_id": old["id"],
            "destination_name": "nas-example",
            "copies": 1,
            "missing": 0,
            "scheduled": False,
        }
    ]
    # The copy keeps its repository, is still listed with its destination and restorable.
    copies = env.client.get(f"/api/v1/stacks/{stack_id}/copies").json()
    assert [(x["id"], x["destination_name"], x["status"]) for x in copies] == [
        (str(copy_id), "nas-example", "ok")
    ]
    # Recorded as a finished operation.
    ops = env.client.get("/api/v1/operations?type=destination.change").json()["items"]
    assert len(ops) == 1 and ops[0]["state"] == "succeeded" and ops[0]["node_id"] is None
    detail = env.client.get(f"/api/v1/operations/{ops[0]['id']}").json()
    assert detail["can_cancel"] is False and detail["result"] == {"mode": "keep", "kept": 1}
    assert [s["name"] for s in detail["steps"]] == ["switch"]
    # A restore of the kept copy reads it from the old destination's repository.
    r = env.client.post(
        "/api/v1/restores",
        json={"stack_id": str(stack_id), "copy_id": str(copy_id), "mode": "in_place"},
    )
    assert r.status_code == 201, r.text
    restore = env.call(_get, env.runtime, Restore, UUID(r.json()["restore_id"]))
    assert restore.repository_id == repo_id and restore.copy_id == copy_id
    r = env.client.post(f"/api/v1/restores/{r.json()['restore_id']}/cancel")
    assert r.status_code in (200, 202), r.text
    # "Apply retention now" covers every repository holding copies, the current one first.
    assert env.call(_apply_targets, env.runtime, stack_id) == [repo_id]
    new_repo = Repository(
        stack_id=stack_id,
        destination_id=UUID(new["id"]),
        status=RepositoryStatus.READY.value,
    )
    new_repo.path = f"repos/{new_repo.id}"
    env.call(_add, env.runtime, new_repo)
    later = a_copy(env, stack_id, new_repo.id, "c" * 64, "d" * 64)
    assert env.call(_apply_targets, env.runtime, stack_id) == [new_repo.id, repo_id]
    env.call(_drop_copy, env.runtime, later)
    # The old destination holds linked copies: it cannot be removed.
    r = env.client.request(
        "DELETE",
        f"/api/v1/destinations/{old['id']}",
        json={"name": "nas-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 409 and r.json()["code"] == "destination_has_copies"
    # Moving back needs nothing (no copies on the new destination yet).
    r = env.client.put(url, json={"destination_id": old["id"]})
    assert r.status_code == 200 and r.json()["copies"] == 1


async def _finish(runtime: Any, op_id: UUID) -> None:
    async with runtime.session_factory() as db:
        op = await db.get(Operation, op_id)
        assert op is not None
        op.status = "failed"
        op.finished_at = utcnow()
        await db.commit()


def test_no_change_while_a_restore_of_the_stack_is_open(env: Env) -> None:
    """An in-place restore may still take its safety copy on the current destination: the
    change (keep or not) waits for it instead of failing it."""
    old = create_destination(env, local_form(env.work / "nas"))
    new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    repo_id = ready_repository(env, stack_id, old["id"])
    a_copy(env, stack_id, repo_id, "a" * 64, "b" * 64)
    restore = Operation(
        type="restore",
        node_id=None,
        stack_id=stack_id,
        status="pending",
        requested_by="admin-example",
        deadline_at=utcnow() + timedelta(hours=12),
    )
    env.call(_add, env.runtime, restore)
    url = f"/api/v1/stacks/{stack_id}/destination"
    r = env.client.put(url, json={"destination_id": new["id"], "keep_copies": True})
    assert r.status_code == 409 and r.json()["code"] == "restore_in_progress"
    assert env.client.get(url).json()["destination_name"] == "nas-example"
    env.call(_finish, env.runtime, restore.id)
    r = env.client.put(url, json={"destination_id": new["id"], "keep_copies": True})
    assert r.status_code == 200 and r.json()["destination_name"] == "nas-2"


def test_move_needs_step_up_and_the_stack_name(env: Env) -> None:
    old = create_destination(env, local_form(env.work / "nas"))
    new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    url = f"/api/v1/stacks/{stack_id}/destination/move"
    body = {"destination_id": new["id"], "name": "example"}
    r = env.client.post(url, json=body)
    assert r.status_code == 403 and r.headers["X-Ferryway-Step-Up"] == "required"
    r = env.client.post(
        url, json={**body, "name": "other"}, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
    link_stack(env, stack_id, old["id"])
    r = env.client.post(url, json=body, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 409 and r.json()["code"] == "no_copies"
    r = env.client.post(
        url, json={**body, "destination_id": old["id"]}, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 409 and r.json()["code"] == "same_destination"
    with session_of(env.client) as db:
        assert not db(select(Operation).where(Operation.type == "destination.change"))


async def _opened(runtime: Any, repository_id: UUID) -> None:
    async with runtime.session_factory() as db:
        repo = await db.get(Repository, repository_id)
        assert repo is not None
        repo.restic_id = "c" * 64  # opened once by restic
        await db.commit()


def test_a_busy_refusal_leaves_the_step_up_code_unspent(env: Env) -> None:
    old = create_destination(env, local_form(env.work / "nas"))
    new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    repo_id = ready_repository(env, stack_id, old["id"])
    a_copy(env, stack_id, repo_id, "a" * 64, "b" * 64)
    env.call(_opened, env.runtime, repo_id)
    # A backup holds a shared row on the old repository.
    backup = Operation(
        type="backup",
        node_id=None,
        stack_id=stack_id,
        status="running",
        requested_by="system",
        deadline_at=utcnow() + timedelta(hours=1),
        repository_id=repo_id,
    )
    row = ResourceLock(
        resource_type="repository", resource_id=repo_id, operation_id=backup.id, mode="shared"
    )
    env.call(_add, env.runtime, backup)
    env.call(_add, env.runtime, row)
    url = f"/api/v1/stacks/{stack_id}/destination/move"
    body = {"destination_id": new["id"], "name": "example"}
    code = step_up(env.c, env.admin.secret)
    r = env.client.post(url, json=body, headers=code)
    assert r.status_code == 409 and r.json()["code"] == "repository_busy", r.text
    # The same code again: not spent, so the refusal is again the busy repository.
    r = env.client.post(url, json=body, headers=code)
    assert r.status_code == 409 and r.json()["code"] == "repository_busy", r.text
    with session_of(env.client) as db:
        assert not db(select(Operation).where(Operation.type == "destination.change"))
        assert [lk.operation_id for lk in db(select(ResourceLock))] == [backup.id]


def _restic(repo: Path, password: str, *args: str, stdin: bytes | None = None) -> str:
    assert RESTIC is not None
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "RESTIC_PASSWORD": password}  # noqa: S108
    proc = subprocess.run(  # noqa: S603 - test helper, fixed program
        [RESTIC, "-r", str(repo), "--no-cache", *args],
        env=env,
        input=stdin,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-300:]
    return proc.stdout.decode()


@pytest.mark.skipif(
    not (RESTIC and RCLONE), reason="restic and rclone not available (./dev py-test-restic)"
)
def test_move_end_to_end_through_rclone(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    assert RESTIC is not None and RCLONE is not None
    with central(
        tmp_path, database_url, caplog, c, rclone=Path(RCLONE), restic=Path(RESTIC)
    ) as env:
        old = create_destination(env, local_form(env.work / "nas"))
        new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
        node = add_node(env.client, env.agent, env.c, env.admin)
        stack_id = add_stack(env, node.node_id)
        link_stack(env, stack_id, old["id"])
        r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
        assert r.status_code == 200 and r.json()["repository"]["status"] == "ready", r.text
        source_id = UUID(r.json()["repository"]["id"])
        keys = env.runtime.keys
        source_path = env.work / "nas" / "ferryway" / "repos" / str(source_id)
        source_password = keys.repository_password(source_id)
        made = []
        for n in range(2):
            out = _restic(
                source_path,
                source_password,
                "backup",
                "--stdin",
                "--stdin-filename",
                "data",
                "--json",
                "--host",
                node.node_id,
                "--tag",
                f"fw-stack={stack_id}",
                stdin=os.urandom(4000 + n),
            )
            sid = next(
                json.loads(line)["snapshot_id"] for line in out.splitlines() if '"summary"' in line
            )
            made.append(sid)
            a_copy(env, stack_id, source_id, sid, None)
        url = f"/api/v1/stacks/{stack_id}/destination"
        r = env.client.put(url, json={"destination_id": new["id"]})
        assert r.status_code == 409 and r.json()["code"] == "stack_has_copies"
        r = env.client.post(
            f"{url}/move",
            json={"destination_id": new["id"], "name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        op_id = r.json()["operation_id"]
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            detail = env.client.get(f"/api/v1/operations/{op_id}").json()
            if detail["state"] not in ("waiting", "running"):
                break
            time.sleep(0.2)
        assert detail["state"] == "succeeded", detail
        assert [s["state"] for s in detail["steps"]] == ["done"] * 5
        assert detail["type"] == "destination.change" and detail["can_cancel"] is False
        out = env.client.get(url).json()
        assert out["destination_name"] == "nas-2" and out["copies"] == 2
        assert out["kept_elsewhere"] == []
        with session_of(env.client) as db:
            (target,) = db(
                select(Repository).where(
                    Repository.stack_id == stack_id, Repository.destination_id == UUID(new["id"])
                )
            )
        target_path = env.work / "nas2" / "ferryway" / "repos" / str(target.id)
        listed = json.loads(
            _restic(target_path, keys.repository_password(target.id), "snapshots", "--json")
        )
        assert sorted(s["original"] for s in listed) == sorted(made)
        assert json.loads(_restic(source_path, source_password, "snapshots", "--json")) == []
        copies = env.client.get(f"/api/v1/stacks/{stack_id}/copies").json()
        assert {x["destination_name"] for x in copies} == {"nas-2"}
        assert {x["data_snapshot_id"] for x in copies} == {s["id"] for s in listed}
        # Neither password reached a log line or the operation's answer.
        logs = env.client.get(f"/api/v1/operations/{op_id}/logs").json()["lines"]
        text = json.dumps(logs) + json.dumps(detail) + caplog.text
        assert source_password not in text
        assert keys.repository_password(target.id) not in text
        # The old destination, emptied by the move and linked to no stack, can be removed:
        # its repository row and the history of the moved-away copies go with it.
        r = env.client.request(
            "DELETE",
            f"/api/v1/destinations/{old['id']}",
            json={"name": old["name"]},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
        with session_of(env.client) as db:
            assert db(select(Repository).where(Repository.id == source_id)) == []
            assert db(select(BackupCopy).where(BackupCopy.repository_id == source_id)) == []
        assert len(env.client.get(f"/api/v1/stacks/{stack_id}/copies").json()) == 2


async def _set_copy(runtime: Any, copy_id: UUID, values: dict[str, Any]) -> None:
    async with runtime.session_factory() as db:
        copy = await db.get(BackupCopy, copy_id)
        assert copy is not None
        for key, value in values.items():
            setattr(copy, key, value)
        await db.commit()


async def _schedule_to(runtime: Any, stack_id: UUID, destination_id: UUID) -> UUID:
    async with runtime.session_factory() as db:
        row = Schedule(
            name="s",
            name_key="s",
            at_time="02:30",
            weekdays=[0],
            time_zone="UTC",
            created_by="t",
            active_since=utcnow(),
        )
        db.add(row)
        await db.flush()
        db.add(ScheduleItem(schedule_id=row.id, stack_id=stack_id, position=0))
        db.add(ScheduleScope(schedule_id=row.id, destination_id=destination_id))
        await db.commit()
        return row.id


async def _unschedule(runtime: Any, schedule_id: UUID) -> None:
    async with runtime.session_factory() as db:
        scope = await db.get(ScheduleScope, schedule_id)
        await db.delete(scope)
        await db.commit()


def test_old_copies_delete_refusals(env: Env) -> None:
    old = create_destination(env, local_form(env.work / "nas"))
    new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    repo_id = ready_repository(env, stack_id, old["id"])
    copy_id = a_copy(env, stack_id, repo_id, "a" * 64, "b" * 64)
    url = f"/api/v1/stacks/{stack_id}/old-copies/delete"
    body = {"destination_id": old["id"], "name": "example"}

    def ask(payload: dict[str, Any]) -> Any:
        return env.client.post(url, json=payload, headers=step_up(env.c, env.admin.secret))

    # Still the current destination: its copies follow retention.
    r = ask(body)
    assert r.status_code == 409 and r.json()["code"] == "current_destination", r.text
    r = env.client.put(
        f"/api/v1/stacks/{stack_id}/destination",
        json={"destination_id": new["id"], "keep_copies": True},
    )
    assert r.status_code == 200, r.text
    # A step-up code and the stack name typed again.
    r = env.client.post(url, json=body)
    assert r.status_code in (401, 403), r.text
    r = ask({**body, "name": "other"})
    assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
    r = ask({**body, "destination_id": new["id"]})
    assert r.status_code == 409 and r.json()["code"] == "current_destination"
    # A schedule still sends copies there: in use, not left behind.
    schedule_id = env.call(_schedule_to, env.runtime, UUID(str(stack_id)), UUID(old["id"]))
    kept = env.client.get(f"/api/v1/stacks/{stack_id}/destination").json()["kept_elsewhere"]
    assert kept[0]["scheduled"] is True
    r = ask(body)
    assert r.status_code == 409 and r.json()["code"] == "scheduled_destination"
    env.call(_unschedule, env.runtime, schedule_id)
    # A pinned copy is unpinned first; one whose metadata is being written waits.
    env.call(_set_copy, env.runtime, copy_id, {"pinned": True})
    r = ask(body)
    assert r.status_code == 409 and r.json()["code"] == "copy_pinned"
    env.call(_set_copy, env.runtime, copy_id, {"pinned": False, "status": "meta_pending"})
    r = ask(body)
    assert r.status_code == 409 and r.json()["code"] == "copy_meta_pending"
    env.call(_set_copy, env.runtime, copy_id, {"status": "ok"})
    # Busy: a backup holds a shared row; the code stays unspent and nothing is queued.
    backup = Operation(
        type="backup",
        node_id=None,
        stack_id=stack_id,
        status="running",
        requested_by="system",
        deadline_at=utcnow() + timedelta(hours=1),
        repository_id=repo_id,
    )
    row = ResourceLock(
        resource_type="repository", resource_id=repo_id, operation_id=backup.id, mode="shared"
    )
    env.call(_add, env.runtime, backup)
    env.call(_add, env.runtime, row)
    code = step_up(env.c, env.admin.secret)
    for _ in range(2):
        r = env.client.post(url, json=body, headers=code)
        assert r.status_code == 409 and r.json()["code"] == "repository_busy", r.text
    with session_of(env.client) as db:
        assert not db(select(Operation).where(Operation.type == "forget"))
        refusals = db(
            select(AuditEntry).where(
                AuditEntry.action == "stack.old_copies.delete", AuditEntry.outcome == "failure"
            )
        )
        assert {e.detail["reason"] for e in refusals} >= {
            "current_destination",
            "name_mismatch",
            "copy_pinned",
            "repository_busy",
        }
    # Nothing left there: nothing to delete.
    env.call(_set_copy, env.runtime, copy_id, {"status": "forgotten"})
    r = ask(body)
    assert r.status_code == 409 and r.json()["code"] == "no_old_copies"
    # A copy chosen for removal by a deletion that stopped halfway is still there: listed, and
    # a new request may finish it. Never against a disabled or failing destination: the code
    # stays unspent and the refusal points to "Remove from catalog", for a failing destination
    # only after it is disabled.
    env.call(_set_copy, env.runtime, copy_id, {"status": "forget_pending"})
    kept = env.client.get(f"/api/v1/stacks/{stack_id}/destination").json()["kept_elsewhere"]
    assert [(k["destination_id"], k["copies"]) for k in kept] == [(old["id"], 1)]
    code = step_up(env.c, env.admin.secret)
    for values, reason in (
        ({"enabled": False, "status": "disabled"}, "destination_disabled"),
        ({"enabled": True, "status": "failing"}, "destination_failing"),
    ):
        env.call(_set_destination, env.runtime, UUID(old["id"]), values)
        r = env.client.post(url, json=body, headers=code)
        assert r.status_code == 409 and r.json()["code"] == reason, r.text
        assert "remove it from the catalog" in r.json()["detail"]
        assert ("disable it first" in r.json()["detail"]) == (reason == "destination_failing")
    with session_of(env.client) as db:
        assert not db(select(Operation).where(Operation.type == "forget"))
        refusals = db(
            select(AuditEntry).where(
                AuditEntry.action == "stack.old_copies.delete", AuditEntry.outcome == "failure"
            )
        )
        assert {e.detail["reason"] for e in refusals} >= {
            "destination_disabled",
            "destination_failing",
        }


async def _set_destination(runtime: Any, destination_id: UUID, values: dict[str, Any]) -> None:
    async with runtime.session_factory() as db:
        row = await db.get(Destination, destination_id)
        assert row is not None
        for key, value in values.items():
            setattr(row, key, value)
        await db.commit()


@pytest.mark.skipif(
    not (RESTIC and RCLONE), reason="restic and rclone not available (./dev py-test-restic)"
)
def test_old_copies_deleted_then_the_old_destination_removed(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> None:
    assert RESTIC is not None and RCLONE is not None
    with central(
        tmp_path, database_url, caplog, c, rclone=Path(RCLONE), restic=Path(RESTIC)
    ) as env:
        old = create_destination(env, local_form(env.work / "nas"))
        new = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
        node = add_node(env.client, env.agent, env.c, env.admin)
        stack_id = add_stack(env, node.node_id)
        link_stack(env, stack_id, old["id"])
        r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
        assert r.status_code == 200 and r.json()["repository"]["status"] == "ready", r.text
        source_id = UUID(r.json()["repository"]["id"])
        source_path = env.work / "nas" / "ferryway" / "repos" / str(source_id)
        source_password = env.runtime.keys.repository_password(source_id)
        old_copies = []
        for n in range(2):
            out = _restic(
                source_path,
                source_password,
                "backup",
                "--stdin",
                "--stdin-filename",
                "data",
                "--json",
                "--host",
                node.node_id,
                "--tag",
                f"fw-stack={stack_id}",
                stdin=os.urandom(4000 + n),
            )
            sid = next(
                json.loads(line)["snapshot_id"] for line in out.splitlines() if '"summary"' in line
            )
            old_copies.append(a_copy(env, stack_id, source_id, sid, None))
        url = f"/api/v1/stacks/{stack_id}/destination"
        r = env.client.put(url, json={"destination_id": new["id"], "keep_copies": True})
        assert r.status_code == 200, r.text
        # A copy on the new destination (catalog row only): never touched.
        new_repo = Repository(
            stack_id=stack_id, destination_id=UUID(new["id"]), status=RepositoryStatus.READY.value
        )
        new_repo.path = f"repos/{new_repo.id}"
        env.call(_add, env.runtime, new_repo)
        current = a_copy(env, stack_id, new_repo.id, "c" * 64, "d" * 64)
        # The newest old copy is protected by retention: a delete by hand refuses it.
        copies = env.client.get(f"/api/v1/stacks/{stack_id}/copies").json()
        newest = next(x for x in copies if x["id"] == str(old_copies[-1]))
        assert newest["retention_state"] == "kept"
        r = env.client.post(
            f"/api/v1/stacks/{stack_id}/old-copies/delete",
            json={"destination_id": old["id"], "name": "example"},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.text
        op_id = r.json()["operation_id"]
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            detail = env.client.get(f"/api/v1/operations/{op_id}").json()
            if detail["state"] not in ("waiting", "running"):
                break
            time.sleep(0.2)
        assert detail["state"] == "succeeded", detail
        assert detail["type"] == "forget" and detail["node_id"] is None
        assert [(s["name"], s["state"]) for s in detail["steps"]] == [
            ("forget", "done"),
            ("prune", "done"),
        ]
        assert detail["steps"][0]["message"] == "old_copies_deleted:2"
        listed = env.client.get(f"/api/v1/operations?stack_id={stack_id}&type=forget").json()
        assert [o["id"] for o in listed["items"]] == [op_id]
        assert json.loads(_restic(source_path, source_password, "snapshots", "--json")) == []
        with session_of(env.client) as db:
            rows = db(select(BackupCopy).where(BackupCopy.stack_id == stack_id))
            states = {row.id: row.status for row in rows}
            (entry,) = db(
                select(AuditEntry).where(
                    AuditEntry.action == "stack.old_copies.delete",
                    AuditEntry.outcome == "success",
                )
            )
        assert states == {old_copies[0]: "forgotten", old_copies[1]: "forgotten", current: "ok"}
        assert entry.detail["operation"] == op_id and entry.detail["copies"] == 2
        assert env.client.get(url).json()["kept_elsewhere"] == []
        assert source_password not in caplog.text
        # The old destination, linked to no stack and emptied, can be removed now.
        r = env.client.request(
            "DELETE",
            f"/api/v1/destinations/{old['id']}",
            json={"name": old["name"]},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 200, r.text
