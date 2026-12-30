"""Second destination of a stack through the API (phase 3): choice and refusals, one line per
backup with its places, pins in both, removal that keeps the copies, promotion of one stack and of
a lost destination, and the alert of a copy missing for a day. Every value is invented."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Operation
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_destinations import Repository, StackDestination
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.db.models_seconds import StackSecondDestination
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
from tests.helpers import Clock, install_clock, step_up
from tests.test_destination_change_api import _get, a_copy


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


class Two:
    """A stack with a copy on its main destination, and a second destination to choose."""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.main = create_destination(env, local_form(env.work / "nas"))
        self.other = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
        node = add_node(env.client, env.agent, env.c, env.admin)
        self.stack = add_stack(env, node.node_id)
        self.repo = ready_repository(env, self.stack, self.main["id"])
        self.copy = a_copy(env, self.stack, self.repo, "a" * 64, "b" * 64)
        self.url = f"/api/v1/stacks/{self.stack}/second-destination"

    def choose(self) -> Any:
        return self.env.client.put(self.url, json={"destination_id": self.other["id"]})

    def copied(self) -> UUID:
        """What ``copy.second`` leaves: the repository there and the row of the copy."""
        repo = Repository(
            stack_id=self.stack, destination_id=UUID(self.other["id"]), status="ready"
        )
        repo.path = f"repos/{repo.id}"
        there = BackupCopy(
            stack_id=self.stack,
            repository_id=repo.id,
            origin_copy_id=self.copy,
            kind="manual",
            data_snapshot_id="c" * 64,
            meta_snapshot_id="d" * 64,
            snapshot_time=utcnow() - timedelta(hours=1),
            status="ok",
        )
        self.env.call(_add, self.env.runtime, repo, there)
        return there.id

    def copies(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = self.env.client.get(
            f"/api/v1/stacks/{self.stack}/copies"
        ).json()
        return out

    def row(self, copy_id: UUID) -> Any:
        return self.env.call(_get, self.env.runtime, BackupCopy, copy_id)

    def promote(self, name: str = "example") -> Any:
        return self.env.client.post(
            f"{self.url}/promote",
            json={"name": name},
            headers=step_up(self.env.c, self.env.admin.secret),
        )


def test_choice_and_refusals(env: Env) -> None:
    t = Two(env)
    assert env.client.get(t.url).json()["destination_id"] is None
    r = env.client.put(t.url, json={"destination_id": t.main["id"]})
    assert (r.status_code, r.json()["code"]) == (409, "same_destination")
    r = t.choose()
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["destination_name"], out["copies"], out["missing"]) == ("nas-2", 0, 1)
    assert [x["id"] for x in out["missing_copies"]] == [str(t.copy)]
    # The main destination never becomes the second one by the ordinary paths.
    main_url = f"/api/v1/stacks/{t.stack}/destination"
    body = {"destination_id": t.other["id"], "keep_copies": True}
    r = env.client.put(main_url, json=body)
    assert (r.status_code, r.json()["code"]) == (409, "is_second_destination")
    r = env.client.post(
        f"{main_url}/move",
        json={"destination_id": t.other["id"], "name": "example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert (r.status_code, r.json()["code"]) == (409, "is_second_destination")
    # In use: it cannot be deleted.
    r = env.client.request(
        "DELETE",
        f"/api/v1/destinations/{t.other['id']}",
        json={"name": "nas-2"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert (r.status_code, r.json()["code"]) == (409, "destination_has_stacks")


def test_one_line_per_backup_and_pins_in_both_places(env: Env) -> None:
    t = Two(env)
    t.choose()
    there = t.copied()
    (line,) = t.copies()
    assert line["id"] == str(t.copy)
    assert line["other_places"] == [
        {
            "copy_id": str(there),
            "destination_id": t.other["id"],
            "destination_name": "nas-2",
            "status": "ok",
        }
    ]
    assert env.client.get(f"/api/v1/stacks/{t.stack}/destination").json()["kept_elsewhere"] == []
    assert env.client.post(f"/api/v1/copies/{t.copy}/pin", json={}).status_code == 200
    assert t.row(there).pinned and t.row(t.copy).pinned
    assert env.client.post(f"/api/v1/copies/{there}/unpin").status_code == 200
    assert not t.row(there).pinned and not t.row(t.copy).pinned

    async def forget(runtime: Any) -> None:
        async with runtime.session_factory() as db:
            row = await db.get(BackupCopy, t.copy)
            row.status = "forgotten"
            await db.commit()

    env.call(forget, env.runtime)  # retention removed it here: the one there is listed alone
    (line,) = t.copies()
    assert (line["id"], line["destination_name"]) == (str(there), "nas-2")


def test_removal_keeps_the_copies(env: Env) -> None:
    t = Two(env)
    t.choose()
    there = t.copied()
    old = f"/api/v1/stacks/{t.stack}/old-copies/delete"
    body = {"destination_id": t.other["id"], "name": "example"}
    r = env.client.post(old, json=body, headers=step_up(env.c, env.admin.secret))
    assert (r.status_code, r.json()["code"]) == (409, "second_destination")
    r = env.client.delete(t.url)
    assert r.status_code == 200 and r.json()["destination_id"] is None
    assert t.row(there).status == "ok"
    kept = env.client.get(f"/api/v1/stacks/{t.stack}/destination").json()["kept_elsewhere"]
    assert [(k["destination_name"], k["copies"]) for k in kept] == [("nas-2", 1)]
    r = env.client.delete(t.url)
    assert (r.status_code, r.json()["code"]) == (409, "no_second")


def test_promotion_and_the_way_back(env: Env) -> None:
    t = Two(env)
    t.choose()
    r = t.promote()
    assert (r.status_code, r.json()["code"]) == (409, "second_empty")
    there = t.copied()
    assert env.client.post(f"{t.url}/promote", json={"name": "example"}).status_code in (401, 403)
    r = t.promote("other")
    assert (r.status_code, r.json()["code"]) == (422, "name_mismatch")
    r = t.promote()
    assert r.status_code == 200, r.text
    out = env.client.get(f"/api/v1/stacks/{t.stack}/destination").json()
    assert (out["destination_name"], out["copies"]) == ("nas-2", 1)
    assert [k["destination_name"] for k in out["kept_elsewhere"]] == ["nas-example"]
    assert env.client.get(t.url).json()["destination_id"] is None
    assert t.row(there).origin_copy_id is None and t.row(t.copy).origin_copy_id == there
    (line,) = t.copies()
    assert line["id"] == str(there)
    # The old main can be the second one now, and nothing has to be copied again.
    r = env.client.put(t.url, json={"destination_id": t.main["id"]})
    assert r.status_code == 200 and (r.json()["copies"], r.json()["missing"]) == (1, 0)


def test_a_lost_destination_is_replaced_for_every_stack(env: Env) -> None:
    t = Two(env)
    t.choose()
    t.copied()

    async def node_of(runtime: Any) -> UUID:
        async with runtime.session_factory() as db:
            from ferryway_central.db.models import Stack

            stack = await db.get(Stack, t.stack)
            node: UUID = stack.node_id
            return node

    alone = add_stack(env, env.call(node_of, env.runtime), "without")
    link_stack(env, alone, t.main["id"])
    r = env.client.post(
        f"/api/v1/destinations/{t.main['id']}/promote-seconds",
        json={"name": "nas-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text
    assert r.json()["promoted"] == 1
    assert [(x["name"], x["code"]) for x in r.json()["left"]] == [("without", "no_second")]
    main = env.call(_get, env.runtime, StackDestination, t.stack)
    assert main.destination_id == UUID(t.other["id"])


def test_alert_after_a_day_and_closed_when_nothing_is_missing(env: Env) -> None:
    t = Two(env)
    t.choose()

    async def check(runtime: Any, hours: int) -> list[tuple[str, str]]:
        await runtime.second_copies.check_late(utcnow() + timedelta(hours=hours))
        async with runtime.session_factory() as db:
            rows = await db.scalars(select(Alert).where(Alert.event == "second_copy_failed"))
            return [(a.severity, a.status) for a in rows]

    assert env.call(check, env.runtime, 23) == []
    assert env.call(check, env.runtime, 25) == [("high", "open")]
    t.copied()
    ((_, state),) = env.call(check, env.runtime, 25)
    assert state == "closed"


def test_a_running_copy_blocks_the_changes_and_can_be_cancelled(env: Env) -> None:
    t = Two(env)
    t.choose()
    op = Operation(
        type="copy.second",
        node_id=None,
        stack_id=t.stack,
        status="running",
        requested_by="system",
        deadline_at=utcnow(),
        repository_id=t.repo,
    )
    env.call(_add, env.runtime, op)
    r = env.client.delete(t.url)
    assert (r.status_code, r.json()["code"]) == (409, "second_copy_running")
    assert env.client.get(t.url).json()["operation_id"] == str(op.id)
    assert env.client.get(f"/api/v1/operations/{op.id}").json()["can_cancel"] is True
    assert env.call(_get, env.runtime, StackSecondDestination, t.stack) is not None


def test_a_former_second_destination_becomes_the_main_one_keeping_the_copies(env: Env) -> None:
    t = Two(env)
    t.choose()
    there = t.copied()
    assert env.client.delete(t.url).status_code == 200
    body = {"destination_id": t.other["id"], "keep_copies": True}
    r = env.client.put(f"/api/v1/stacks/{t.stack}/destination", json=body)
    assert r.status_code == 200, r.text
    # The copies of the main destination are never the copy of another one.
    assert t.row(there).origin_copy_id is None and t.row(t.copy).origin_copy_id == there
    third = create_destination(env, local_form(env.work / "nas3", name="nas-3"))
    r = env.client.put(t.url, json={"destination_id": third["id"]})
    assert r.status_code == 200 and r.json()["missing"] == 1, r.text
