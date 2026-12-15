"""Stage 9 API on a running central with a fake restic program: retention policy and preview
(equal to the applied plan), typed names and step-up, copies (pin, delete), repositories
(check, prune), unknown snapshots, the window and passes, Activity rows without a node, roles,
and no secret in any answer."""

import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ferryway_central.config import Settings
from ferryway_central.destinations.locks import LOCKS
from tests.agents import wait_until
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Admin,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    step_up,
)
from tests.maintenance_fixtures import (
    PASSWORD,
    FakeAccess,
    World,
    add_copy,
    hexid,
    make_world,
    snap,
)

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value


class Env:
    def __init__(self, client: TestClient, admin: Admin, c: Clock, world: World) -> None:
        self.client, self.admin, self.c, self.world = client, admin, c, world
        self.access: FakeAccess = world.runtime.maintenance_access

    @property
    def stack(self) -> str:
        return str(self.world.stack_id)

    @property
    def repo(self) -> str:
        return str(self.world.repository_id)

    def wait_final(self, op_id: str) -> dict[str, Any]:
        body: dict[str, Any] = {}

        def done() -> bool:
            nonlocal body
            body = self.client.get(f"/api/v1/operations/{op_id}").json()
            return body["state"] in ("succeeded", "failed", "skipped")

        wait_until(done, 10)
        # The operation is final just before the job lets go of the repository; a job asked for
        # in between would find it busy and wait 10 minutes.
        wait_until(lambda: not LOCKS.in_maintenance(self.world.repository_id), 10)
        return body


@pytest.fixture
def env(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Env]:
    caplog.set_level(logging.INFO)
    c = install_clock(monkeypatch)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        runtime = client.app.state.runtime  # type: ignore[attr-defined]
        access = FakeAccess(tmp_path)
        portal = client.portal
        assert portal is not None
        world = portal.call(make_world, runtime.session_factory, access)
        runtime.maintenance_access = access
        env = Env(client, admin, c, world)
        # Five daily copies, with their snapshots in the fake repository.
        state: dict[str, Any] = {"snapshots": []}
        for day in range(5):
            at = c.now - timedelta(days=5 - day)
            data, meta = hexid(day + 1, "d"), hexid(day + 1, "e")
            _copy, op_id = portal.call(_add, world, at, data, meta)
            tags = [f"fw-stack={world.stack_id}", f"fw-op={op_id}"]
            state["snapshots"] += [
                snap(data, at, host=str(world.node_id), tags=[*tags, "fw-kind=data"]),
                snap(meta, at, host=str(world.node_id), tags=[*tags, "fw-kind=meta"]),
            ]
        access.write(world.repository_id, state)
        yield env


async def _set_status(world: World, copy_id: str, status: str) -> None:
    from uuid import UUID

    from ferryway_central.db.models_operations import BackupCopy

    async with world.sessions() as db:
        row = await db.get(BackupCopy, UUID(copy_id))
        assert row is not None
        row.status = status
        await db.commit()


async def _add_gone_unknown(world: World, snapshot_id: str, at: Any) -> None:
    from ferryway_central.db.models_maintenance import UnknownSnapshot

    async with world.sessions() as db:
        db.add(
            UnknownSnapshot(
                repository_id=world.repository_id,
                snapshot_id=snapshot_id,
                first_seen_at=at,
                last_seen_at=at,
                gone_at=at,
            )
        )
        await db.commit()


async def _add(world: World, at: Any, data: str, meta: str) -> Any:
    return await add_copy(world, at, data_id=data, meta_id=meta)


def copies(env: Env, **params: Any) -> list[dict[str, Any]]:
    r = env.client.get(f"/api/v1/stacks/{env.stack}/copies", params=params)
    assert r.status_code == 200, r.text
    rows: list[dict[str, Any]] = r.json()
    return rows


def test_policy_preview_is_the_applied_plan(env: Env) -> None:
    client = env.client
    r = client.get(f"/api/v1/stacks/{env.stack}/retention")
    assert r.json()["source"] == "default"
    default = {"keep_last": 0, "daily": 7, "weekly": 4, "monthly": 6, "yearly": 0}
    assert r.json()["policy"] == default
    assert {c["retention_state"] for c in copies(env)} == {"kept"}
    url = f"/api/v1/stacks/{env.stack}/retention"
    for bad in (
        {"keep_last": 0, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0},
        {"keep_last": 1001, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0},
        {"keep_last": -1, "daily": 1, "weekly": 0, "monthly": 0, "yearly": 0},
    ):
        r = client.put(url, json=bad)
        assert (r.status_code, r.json()["code"]) == (422, "retention_invalid")
    policy = {"keep_last": 2, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0}
    preview = client.post(f"{url}/preview", json={"policy": policy}).json()
    assert len(preview["forget"]) == 3 and len(preview["newly_forgotten"]) == 3
    r = client.put(url, json=policy)
    assert (r.status_code, r.json()["code"]) == (422, "typed_name_required")
    r = client.put(url, json={**policy, "name": "wrong"})
    assert (r.status_code, r.json()["code"]) == (422, "name_mismatch")
    r = client.put(url, json={**policy, "name": "example"})
    assert r.status_code == 200 and r.json()["source"] == "stack"
    # Saving deletes nothing: the copies go at the next forget.
    assert len(copies(env)) == 5
    states = {c["id"]: c["retention_state"] for c in copies(env)}
    assert sorted(i for i, s in states.items() if s == "to_forget") == sorted(preview["forget"])
    r = client.post(f"{url}/apply")
    assert r.status_code == 202
    op = env.wait_final(r.json()["operation_id"])
    assert op["state"] == "succeeded" and op["node_id"] is None and op["type"] == "forget"
    gone = [c["id"] for c in copies(env, include_forgotten=True) if c["status"] == "forgotten"]
    assert sorted(gone) == sorted(preview["forget"])
    # Back to the default needs no name when nothing kept today would go.
    r = client.put(url, json={"use_default": True})
    assert r.status_code == 200 and r.json()["source"] == "default"
    # Activity lists the central's operations with no node.
    items = client.get("/api/v1/operations", params={"type": "forget"}).json()["items"]
    assert items and items[0]["node_id"] is None


def test_pin_and_delete_by_hand(env: Env) -> None:
    client, c, admin = env.client, env.c, env.admin
    rows = copies(env)
    newest, older = rows[0]["id"], rows[2]["id"]
    r = client.post(f"/api/v1/copies/{older}/pin", json={"note": "keep for the audit"})
    assert r.status_code == 200 and r.json()["pinned"] is True
    assert next(x for x in copies(env) if x["id"] == older)["pin_note"] == "keep for the audit"
    long_note = "n" * 120 + "\x07" + "o" * 79  # 200 characters with one control character
    r = client.post(f"/api/v1/copies/{older}/pin", json={"note": long_note})
    assert r.json()["pin_note"] == "n" * 120 + "o" * 79
    url = f"/api/v1/copies/{older}"
    r = client.request("DELETE", url, json={"name": "example"})
    assert r.status_code == 403  # step-up first
    r = client.request("DELETE", url, json={"name": "example"}, headers=step_up(c, admin.secret))
    assert (r.status_code, r.json()["code"]) == (409, "copy_pinned")
    r = client.request(
        "DELETE",
        f"/api/v1/copies/{newest}",
        json={"name": "example"},
        headers=step_up(c, admin.secret),
    )
    assert (r.status_code, r.json()["code"]) == (409, "copy_protected")
    assert client.post(f"/api/v1/copies/{older}/unpin").json()["pinned"] is False
    # A copy whose metadata is still being written is not deleted by hand (Resolved 8).
    pending = rows[1]["id"]
    portal = client.portal
    assert portal is not None
    portal.call(_set_status, env.world, pending, "meta_pending")
    r = client.request(
        "DELETE",
        f"/api/v1/copies/{pending}",
        json={"name": "example"},
        headers=step_up(c, admin.secret),
    )
    assert (r.status_code, r.json()["code"]) == (409, "copy_meta_pending")
    portal.call(_set_status, env.world, pending, "ok")
    r = client.request("DELETE", url, json={"name": "wrong"}, headers=step_up(c, admin.secret))
    assert (r.status_code, r.json()["code"]) == (422, "name_mismatch")
    r = client.request("DELETE", url, json={"name": "example"}, headers=step_up(c, admin.secret))
    assert r.status_code == 202, r.text
    assert env.wait_final(r.json()["operation_id"])["state"] == "succeeded"
    assert older not in [x["id"] for x in copies(env)]


def test_repositories_unknown_snapshots_and_passes(env: Env) -> None:
    client, c, admin = env.client, env.c, env.admin
    state = env.access.state(env.world.repository_id)
    state["snapshots"].append(snap(hexid(77, "a"), c.now, host="node\x07other", tags=["odd"]))
    env.access.write(env.world.repository_id, state)
    r = client.post(f"/api/v1/stacks/{env.stack}/retention/apply")
    env.wait_final(r.json()["operation_id"])
    unknown = client.get("/api/v1/unknown-snapshots", params={"state": "open"}).json()
    assert [u["snapshot_id"] for u in unknown] == [hexid(77, "a")]
    # The state filter is applied before the limit: a newer row in another state comes first.
    assert client.portal is not None
    client.portal.call(_add_gone_unknown, env.world, hexid(78, "a"), c.now + timedelta(days=1))
    one = client.get("/api/v1/unknown-snapshots", params={"state": "open", "limit": 1}).json()
    assert [u["snapshot_id"] for u in one] == [hexid(77, "a")]
    gone = client.get("/api/v1/unknown-snapshots", params={"state": "gone"}).json()
    assert [u["snapshot_id"] for u in gone] == [hexid(78, "a")]
    assert unknown[0]["hostname"] == "nodeother" and unknown[0]["stack_name"] == "example"
    repo = client.get(f"/api/v1/repositories/{env.repo}/maintenance").json()
    assert repo["unknown_open"] == 1 and repo["last_forget_at"] is not None
    uid = unknown[0]["id"]
    r = client.post(f"/api/v1/unknown-snapshots/{uid}/acknowledge")
    assert r.status_code == 200 and r.json()["state"] == "acknowledged"
    r = client.request(
        "DELETE",
        f"/api/v1/unknown-snapshots/{uid}",
        json={"name": "example"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 202, r.text
    env.wait_final(r.json()["operation_id"])
    left = {s["id"] for s in env.access.state(env.world.repository_id)["snapshots"]}
    assert hexid(77, "a") not in left
    removed = client.get("/api/v1/unknown-snapshots", params={"state": "removed"}).json()
    assert [u["id"] for u in removed] == [uid]

    r = client.post(f"/api/v1/repositories/{env.repo}/check", json={"read_all": True})
    assert r.status_code == 202
    assert env.wait_final(r.json()["operation_id"])["state"] == "succeeded"
    repo = client.get(f"/api/v1/repositories/{env.repo}/maintenance").json()
    assert repo["last_check_outcome"] == "passed" and repo["last_full_read_at"] is not None
    # A repository to verify is pruned only on purpose, with the typed name.
    state = env.access.state(env.world.repository_id)
    state["check"] = {"num_errors": 3, "broken_packs": ["ab" * 32]}
    env.access.write(env.world.repository_id, state)
    r = client.post(f"/api/v1/repositories/{env.repo}/check", json={})
    assert env.wait_final(r.json()["operation_id"])["state"] == "failed"
    repo = client.get(f"/api/v1/repositories/{env.repo}/maintenance").json()
    assert repo["to_verify"] and repo["last_check_detail"]["broken_packs"] == 1
    r = client.post(f"/api/v1/repositories/{env.repo}/prune", json={})
    assert (r.status_code, r.json()["code"]) == (409, "repository_to_verify")
    forced = {"force": True, "name": "example"}
    r = client.post(f"/api/v1/repositories/{env.repo}/prune", json=forced)
    assert r.status_code == 202
    assert env.wait_final(r.json()["operation_id"])["state"] == "succeeded"

    body = client.get("/api/v1/maintenance").json()
    assert body["window"] == {"weekday": 6, "at": "05:00", "time_zone": "Europe/Rome"}
    assert body["counts"]["to_verify"] == 1
    r = client.put("/api/v1/maintenance/window", json={"weekday": 2, "at": "03:15"})
    assert r.status_code == 200 and r.json()["window"]["at"] == "03:15"
    r = client.put("/api/v1/maintenance/window", json={"weekday": 7, "at": "03:15"})
    assert r.status_code == 422
    r = client.post("/api/v1/maintenance/run")
    assert r.status_code == 202
    pass_id = r.json()["pass_id"]

    def ended() -> bool:
        passes = client.get("/api/v1/maintenance").json()["passes"]
        return passes[0]["id"] == pass_id and passes[0]["state"] in ("done", "incomplete")

    r2 = client.post("/api/v1/maintenance/run")
    assert r2.status_code in (202, 409)
    wait_until(ended, 10)
    activity = client.get("/api/v1/operations", params={"type": "maintenance"}).json()["items"]
    assert activity and activity[0]["node_name"] is None


def test_default_policy_lists_affected_stacks(env: Env) -> None:
    client = env.client
    body = client.get("/api/v1/retention/default").json()
    assert body["stacks"] == [{"stack_id": env.stack, "stack_name": "example", "would_forget": 0}]
    policy = {"keep_last": 1, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0}
    body = client.post("/api/v1/retention/default/preview", json={"policy": policy}).json()
    assert body["stacks"][0]["would_forget"] == 4
    r = client.put("/api/v1/retention/default", json=policy)
    assert r.status_code == 200
    assert client.get(f"/api/v1/stacks/{env.stack}/retention").json()["policy"]["keep_last"] == 1


def test_roles(env: Env) -> None:
    client, c, admin = env.client, env.c, env.admin
    r = client.post(
        "/api/v1/users",
        json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201, r.text
    copy_id = copies(env)[1]["id"]
    with other_client(client, headers={"X-Requested-With": "ferryway"}) as obs:
        secret, _ = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        for url in (
            f"/api/v1/stacks/{env.stack}/retention",
            f"/api/v1/stacks/{env.stack}/copies",
            "/api/v1/retention/default",
            "/api/v1/maintenance",
            "/api/v1/maintenance/repositories",
            f"/api/v1/repositories/{env.repo}/maintenance",
            "/api/v1/unknown-snapshots",
        ):
            assert obs.get(url).status_code == 200, url
        policy = {"keep_last": 1, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0}
        for method, url, body in (
            ("PUT", f"/api/v1/stacks/{env.stack}/retention", policy),
            ("POST", f"/api/v1/stacks/{env.stack}/retention/preview", {"policy": policy}),
            ("POST", f"/api/v1/stacks/{env.stack}/retention/apply", None),
            ("PUT", "/api/v1/retention/default", policy),
            ("POST", f"/api/v1/copies/{copy_id}/pin", {}),
            ("POST", f"/api/v1/copies/{copy_id}/unpin", None),
            ("POST", f"/api/v1/unknown-snapshots/{copy_id}/acknowledge", None),
            ("POST", f"/api/v1/repositories/{env.repo}/check", {}),
            ("POST", f"/api/v1/repositories/{env.repo}/prune", {}),
            ("PUT", "/api/v1/maintenance/window", {"weekday": 1, "at": "01:00"}),
            ("POST", "/api/v1/maintenance/run", None),
        ):
            assert obs.request(method, url, json=body).status_code == 403, url
        for url in (f"/api/v1/copies/{copy_id}", f"/api/v1/unknown-snapshots/{copy_id}"):
            r = obs.request("DELETE", url, json={"name": "example"}, headers=step_up(c, secret))
            assert r.status_code == 403, url
        # Deleting the copies left on an old destination: administrators only, even with a code.
        r = obs.post(
            f"/api/v1/stacks/{env.stack}/old-copies/delete",
            json={"destination_id": str(env.repo), "name": "example"},
            headers=step_up(c, secret),
        )
        assert r.status_code == 403, r.text


def test_no_secret_in_answers(env: Env) -> None:
    client = env.client
    state = env.access.state(env.world.repository_id)
    state["exit"] = {"forget": [1], "check": [3]}
    state["stderr"] = f"Fatal: {PASSWORD} at /srv/example.test/ferryway/repos"
    env.access.write(env.world.repository_id, state)
    client.put(
        f"/api/v1/stacks/{env.stack}/retention",
        json={
            "keep_last": 1,
            "daily": 0,
            "weekly": 0,
            "monthly": 0,
            "yearly": 0,
            "name": "example",
        },
    )
    texts = []
    # One after the other: a second job on the same repository would wait 10 minutes.
    for url, body in (
        (f"/api/v1/stacks/{env.stack}/retention/apply", None),
        (f"/api/v1/repositories/{env.repo}/check", {}),
    ):
        op_id = client.post(url, json=body).json()["operation_id"]
        texts.append(json.dumps(env.wait_final(op_id)))
        texts.append(client.get(f"/api/v1/operations/{op_id}/logs").text)
    texts.append(client.get(f"/api/v1/repositories/{env.repo}/maintenance").text)
    texts.append(client.get("/api/v1/audit").text)
    texts.append(client.get(f"/api/v1/stacks/{env.stack}/copies").text)
    assert all(PASSWORD not in t and "/srv/example.test" not in t for t in texts)
