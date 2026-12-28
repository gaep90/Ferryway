"""API of the backups of Portainer's configuration: roles, step-up codes, the archive and its
password, copies of removed instances, stacks moved since a copy."""

import hashlib
import logging
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from ferryway_central import settings_store
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Node, Operation, PortainerInstance, Stack, User
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_portainer_backup import (
    PortainerBackup,
    PortainerBackupSettings,
)
from ferryway_central.db.models_restore import StackNodeHistory
from ferryway_central.portainer import archive
from ferryway_central.recovery import hold
from ferryway_central.recovery.restic import ResticError
from tests import secrets_fixtures as sx
from tests.fake_portainer import FakePortainer, stack_record
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Admin,
    Clock,
    complete_setup,
    install_clock,
    login,
    running,
    session_of,
    settle,
    step_up,
)
from tests.portainer_backup_fixtures import QUICK, FakeRepository, FakeRestic

BASE = "/api/v1/portainer-instances"
SETTINGS = {
    "enabled": True,
    "at": "05:30",
    "weekdays": [6, 0, 2, 2],
    "keep": {"keep_last": 3, "daily": 7, "weekly": 0, "monthly": 0, "yearly": 0},
}


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


class Env:
    def __init__(self, client: TestClient, admin: Admin, c: Clock, fake: FakePortainer) -> None:
        self.client, self.admin, self.c, self.fake = client, admin, c, fake
        self.repositories: dict[str, FakeRepository] = {}
        self.service.limits = QUICK
        self.service.restic = self._restic
        r = client.post(
            BASE,
            json={
                "name": "portainer-example",
                "url": "https://portainer.example.test:9443",
                "api_key": sx.PORTAINER_KEY,
            },
            headers=self.up(),
        )
        assert r.status_code == 201, r.text
        settle(client)
        self.id = r.json()["id"]
        self.base = f"{BASE}/{self.id}"

    def _restic(self, _instance: UUID, access: Any) -> FakeRestic:
        return FakeRestic(self.repositories[access.destination_id])

    @property
    def runtime(self) -> Any:
        return self.client.app.state.runtime  # type: ignore[attr-defined]

    @property
    def service(self) -> Any:
        return self.runtime.portainer_backups

    def call(self, fn: Callable[..., Any], *args: Any) -> Any:
        assert self.client.portal is not None
        return self.client.portal.call(fn, *args)

    def up(self) -> dict[str, str]:
        return step_up(self.c, self.admin.secret)

    def rows(self, statement: Any) -> list[Any]:
        with session_of(self.client) as db:
            return db(statement)

    def add(self, *rows: Any) -> None:
        async def go() -> None:
            async with self.runtime.session_factory() as db:
                for row in rows:
                    db.add(row)
                    await db.flush()
                await db.commit()

        self.call(go)

    def destination(self, name: str, folder: Path) -> str:
        row = Destination(name=name, kind="local", params={"path": str(folder)})
        self.repositories[str(row.id)] = FakeRepository()
        self.add(row)
        return str(row.id)

    def backups(self) -> dict[str, Any]:
        r = self.client.get(f"{self.base}/backups")
        assert r.status_code == 200, r.text
        body: dict[str, Any] = r.json()
        return body

    def back_up(self) -> str:
        r = self.client.post(f"{self.base}/backups")
        assert r.status_code == 202, r.text
        self.call(self.service.tick)
        self.call(self.service.idle)
        return str(r.json()["operation_id"])

    def audited(self) -> list[tuple[str, str]]:
        entries = self.rows(select(AuditEntry).order_by(AuditEntry.id))
        return [(e.action, e.outcome) for e in entries if e.action.startswith("portainer_backup.")]


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    caplog.set_level(logging.INFO)
    fake = FakePortainer.with_node()
    with running(Settings(data_dir=tmp_path / "data", database_url=database_url), caplog) as (
        client,
        code,
    ):
        client.app.state.runtime.portainer.transport = fake.transport  # type: ignore[attr-defined]
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield Env(client, admin, c, fake)


def test_settings(env: Env) -> None:
    body = env.backups()
    assert body["settings"] == {
        "enabled": True,
        "at": "04:00",
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "keep": {"keep_last": 0, "daily": 7, "weekly": 4, "monthly": 6, "yearly": 0},
    }
    assert body["next_run_at"] and (body["running"], body["copies"], body["targets"]) == (
        False,
        [],
        [],
    )
    assert len(env.rows(select(PortainerBackupSettings))) == 1  # made with the instance
    url = f"{env.base}/backup-settings"
    r = env.client.put(url, json=SETTINGS)
    assert r.status_code == 403 and r.headers.get("X-Ferryway-Step-Up") == "required"
    r = env.client.put(url, json=SETTINGS, headers=env.up())
    assert r.status_code == 200 and r.json() == {**SETTINGS, "weekdays": [0, 2, 6]}
    assert env.backups()["settings"] == r.json()
    for wrong in (
        {"at": "24:00"},
        {"at": "5:30"},
        {"weekdays": []},
        {"weekdays": [7]},
        {"keep": {"keep_last": 0, "daily": 0, "weekly": 0, "monthly": 0, "yearly": 0}},
        {"password": "x"},
    ):
        r = env.client.put(url, json={**SETTINGS, **wrong}, headers=env.up())
        assert r.status_code == 422, wrong
    r = env.client.put(url, json={**SETTINGS, "enabled": False}, headers=env.up())
    assert r.json()["enabled"] is False and env.backups()["next_run_at"] is None
    r = env.client.put(f"{BASE}/{uuid4()}/backup-settings", json=SETTINGS, headers=env.up())
    assert r.status_code == 404
    assert env.audited() == [("portainer_backup.settings", "success")] * 2


def test_backup_download_and_password(
    env: Env, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    r = env.client.post(f"{env.base}/backups")
    assert (r.status_code, r.json()["code"]) == (409, "no_destination")
    nas = env.destination("nas-example", tmp_path)
    run = env.back_up()
    body = env.backups()
    made = env.fake.backup.archive
    [copy] = body["copies"]
    assert copy == {
        "run_id": run,
        "created_at": copy["created_at"],
        "portainer_version": "2.45.5",
        "size_bytes": len(made),
        "sha256": hashlib.sha256(made).hexdigest(),
        "destinations": [{"destination_id": nas, "name": "nas-example"}],
        "moved_since": [],
        "status": "ok",
    }
    [target] = body["targets"]
    assert (target["destination_id"], target["name"], target["failure_code"]) == (
        nas,
        "nas-example",
        None,
    )
    assert target["last_success_at"] == copy["created_at"]

    url = f"{env.base}/backups/{run}"
    for action in ("download", "password"):
        r = env.client.post(f"{url}/{action}")
        assert r.status_code == 403 and r.headers.get("X-Ferryway-Step-Up") == "required"
        r = env.client.post(f"{env.base}/backups/{uuid4()}/{action}", headers=env.up())
        assert (r.status_code, r.json()["code"]) == (404, "copy_not_found")
    headers = env.up()
    r = env.client.post(f"{url}/download", headers=headers)
    assert r.status_code == 200 and r.content == made
    assert r.headers["Content-Length"] == str(len(made))
    assert r.headers["Content-Disposition"].endswith('.tar.gz.encrypted"')
    assert env.client.post(f"{url}/password", headers=headers).status_code == 403  # one use
    file = tmp_path / "archive"
    file.write_bytes(r.content)
    r = env.client.post(f"{url}/password", headers=env.up())
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    password = r.json()["password"]
    archive.check(file, password)
    assert list(env.service.spool.iterdir()) == []

    # The password is in that one answer only.
    env.c.next_step()
    texts = [
        caplog.text,
        env.client.get(f"{env.base}/backups").text,
        repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
        repr([(o.params, o.result) for o in env.rows(select(Operation))]),
        env.client.get(f"/api/v1/operations/{run}").text,
    ]
    assert not [t for t in texts if password in t or sx.PORTAINER_ENV_SECRET in t]
    assert env.audited() == [
        ("portainer_backup.run", "failure"),
        ("portainer_backup.run", "success"),
        ("portainer_backup.download", "failure"),
        ("portainer_backup.password", "failure"),
        ("portainer_backup.download", "success"),
        ("portainer_backup.password", "success"),
    ]


def test_refusals_of_a_backup(env: Env, tmp_path: Path) -> None:
    env.destination("nas-example", tmp_path)
    r = env.client.post(f"{BASE}/{uuid4()}/backups")
    assert (r.status_code, r.json()["code"]) == (404, "not_found")
    # Its task, or the next tick would end the operation written below.
    env.service._runs[UUID(env.id)] = None
    env.add(
        Operation(
            type="portainer.backup",
            status="running",
            requested_by="system",
            params={"instance_id": env.id},
            deadline_at=env.c.now + timedelta(days=1),
        )
    )
    assert env.backups()["running"] is True
    r = env.client.post(f"{env.base}/backups")
    assert (r.status_code, r.json()["code"]) == (409, "backup_running")

    async def held() -> None:
        async with env.runtime.session_factory() as db:
            value = hold.initial_value(snapshot_id="ab" * 32, catalog_created_at=env.c.now)
            await settings_store.set_value(db, hold.HOLD, value)
            await db.commit()

    env.call(held)
    r = env.client.post(f"{env.base}/backups")
    assert (r.status_code, r.json()["code"]) == (409, "recovery_hold")
    env.service._runs.clear()


def test_a_failure_and_another_destination(env: Env, tmp_path: Path) -> None:
    first = env.destination("nas-example", tmp_path)
    second = env.destination("nas-other", tmp_path)
    run = env.back_up()
    url = f"{env.base}/backups/{run}/download"
    # The first destination is away, or gives something else: the second one answers.
    env.repositories[first].failure = ResticError("connection refused", exit_code=1)
    r = env.client.post(url, headers=env.up())
    assert r.status_code == 200 and r.content == env.fake.backup.archive
    env.repositories[first].failure = None
    for snapshot in env.repositories[first].snapshots:
        env.repositories[first].snapshots[snapshot] = b"something else"
    assert env.client.post(url, headers=env.up()).content == env.fake.backup.archive
    env.repositories[second].failure = ResticError("connection refused", exit_code=1)
    headers = env.up()
    r = env.client.post(url, headers=headers)
    assert (r.status_code, r.json()["code"]) == (502, "destination_unreachable")
    assert list(env.service.spool.iterdir()) == []
    # The code was not spent on a refusal.
    assert env.client.post(url[:-8] + "password", headers=headers).status_code == 200
    env.c.advance(minutes=1)
    env.fake.backup.backup_modes = ["401"]
    env.back_up()
    body = env.backups()
    assert {t["failure_code"] for t in body["targets"]} == {"key_refused"}
    assert all(t["last_success_at"] for t in body["targets"]) and len(body["copies"]) == 1


def test_copies_of_a_removed_instance(env: Env, tmp_path: Path) -> None:
    env.destination("nas-example", tmp_path)
    run = env.back_up()
    [copy] = env.backups()["copies"]
    assert env.client.get("/api/v1/portainer-backups/removed").json() == []
    r = env.client.request("DELETE", env.base, json={"name": "portainer-example"}, headers=env.up())
    assert r.status_code == 200, r.text
    assert env.rows(select(PortainerInstance)) == []
    assert env.client.get(f"{env.base}/backups").status_code == 404
    r = env.client.get("/api/v1/portainer-backups/removed")
    assert r.json() == [
        {"instance_id": env.id, "instance_name": "portainer-example", "copies": [copy]}
    ]
    r = env.client.post(f"{env.base}/backups/{run}/download", headers=env.up())
    assert r.status_code == 200 and r.content == env.fake.backup.archive
    r = env.client.post(f"{env.base}/backups/{run}/password", headers=env.up())
    assert r.status_code == 200 and len(r.json()["password"]) == 43
    assert env.client.post(f"{env.base}/backups").status_code == 404


def test_a_reader_sees_and_changes_nothing(env: Env, tmp_path: Path) -> None:
    env.destination("nas-example", tmp_path)
    run = env.back_up()

    async def demote() -> None:
        async with env.runtime.session_factory() as db:
            await db.execute(update(User).values(role="observer"))
            await db.commit()

    env.call(demote)
    assert len(env.backups()["copies"]) == 1
    assert env.client.get("/api/v1/portainer-backups/removed").status_code == 200
    calls = [
        env.client.put(f"{env.base}/backup-settings", json=SETTINGS, headers=env.up()),
        env.client.post(f"{env.base}/backups"),
        env.client.post(f"{env.base}/backups/{run}/download", headers=env.up()),
        env.client.post(f"{env.base}/backups/{run}/password", headers=env.up()),
    ]
    assert [r.status_code for r in calls] == [403] * 4
    env.client.cookies.clear()
    assert env.client.get(f"{env.base}/backups").status_code == 401
    assert env.client.get("/api/v1/portainer-backups/removed").status_code == 401


def test_stacks_moved_since_a_copy(env: Env, tmp_path: Path) -> None:
    env.destination("nas-example", tmp_path)
    r = env.client.put(f"{env.base}/backup-settings", json=SETTINGS, headers=env.up())
    assert r.status_code == 200  # the two copies of one day are both kept
    instance = UUID(env.id)
    one = Node(name="one", portainer_instance_id=instance)
    two = Node(name="two", portainer_instance_id=instance)
    other = Node(name="other")
    names = ("moved", "back", "restored", "elsewhere", "moved-before")
    stacks = {n: Stack(node_id=two.id, key=f"compose:{n}", kind="compose", name=n) for n in names}
    stacks["back"].node_id = one.id
    env.add(one, two, other, *stacks.values())

    def move(name: str, origin: Node, to: Node, *, of: UUID | None, migrated: bool = True) -> None:
        env.c.advance(minutes=1)
        operation_id = None
        if migrated:
            mig = StackMigration(
                stack_id=stacks[name].id,
                origin_node_id=origin.id,
                target_node_id=to.id,
                created_by="admin-example",
                origin_portainer_instance_id=of,
                state="closed",
            )
            op = Operation(
                type="migration.switch",
                status="succeeded",
                requested_by="system",
                migration_id=mig.id,
                deadline_at=env.c.now,
            )
            env.add(mig, op)
            operation_id = op.id
        env.add(
            StackNodeHistory(
                stack_id=stacks[name].id,
                from_node_id=origin.id,
                to_node_id=to.id,
                at=env.c.now,
                operation_id=operation_id,
                reason="migration" if migrated else "restore",
            )
        )

    move("moved-before", one, two, of=instance)
    env.c.advance(minutes=1)
    env.back_up()
    move("moved", one, two, of=instance)
    move("back", one, two, of=instance)
    move("back", two, one, of=instance)
    move("restored", one, two, of=None, migrated=False)
    move("elsewhere", one, two, of=None)  # migrated, but it was not one of Portainer's
    env.c.advance(minutes=1)
    env.back_up()
    newest, oldest = env.backups()["copies"]
    assert newest["moved_since"] == [] and oldest["moved_since"] == ["moved", "restored"]


def test_a_restored_portainer_with_a_stack_where_it_was(env: Env) -> None:
    """The matching run tells of a record on the node the stack left, once."""
    instance = UUID(env.id)
    one = Node(
        name="one", portainer_instance_id=instance, portainer_endpoint_id=1, docker_engine_id="E1"
    )
    two = Node(
        name="two", portainer_instance_id=instance, portainer_endpoint_id=2, docker_engine_id="E2"
    )
    env.fake.engine_ids = {1: "E1", 2: "E2"}
    stack = Stack(node_id=two.id, key="compose:app", kind="compose", name="app")
    mig = StackMigration(
        stack_id=stack.id,
        origin_node_id=one.id,
        target_node_id=two.id,
        created_by="admin-example",
        state="pending_confirmation",
    )
    env.add(one, two, stack, mig)
    env.add(
        StackNodeHistory(
            stack_id=stack.id,
            from_node_id=one.id,
            to_node_id=two.id,
            at=env.c.now,
            reason="migration",
        )
    )
    env.fake.stacks = [stack_record(7, "app", 1)]

    def alerts() -> list[Alert]:
        env.call(env.runtime.portainer.sync_all)
        return env.rows(
            select(Alert)
            .where(Alert.event == "portainer_stack_elsewhere")
            .order_by(Alert.created_at)
        )

    def change(model: Any, **values: Any) -> None:
        async def go() -> None:
            async with env.runtime.session_factory() as db:
                await db.execute(update(model).values(**values))
                await db.commit()

        env.call(go)

    assert alerts() == []  # the migration still has both sides
    change(StackMigration, state="closed")
    [notice] = alerts()
    assert (notice.status, notice.severity, notice.stack_id) == ("open", "medium", stack.id)
    assert notice.params["node"] == "one" and notice.params["portainer"] == "portainer-example"
    assert len(alerts()) == 1
    # Closed by hand: the same record is not told again; another one is.
    r = env.client.post(f"/api/v1/alerts/{notice.id}/close")
    assert r.status_code == 200, r.text
    assert [a.status for a in alerts()] == ["closed"]
    env.c.advance(minutes=1)
    env.fake.stacks = [stack_record(9, "app", 1)]
    assert [a.status for a in alerts()] == ["closed", "open"]
    # The record goes: over. A record where the stack is says nothing.
    env.fake.stacks = [stack_record(9, "app", 2)]
    last = alerts()[-1]
    assert (last.status, last.closed_by) == ("closed", "system")


def test_an_unchecked_copy_is_told(env: Env, tmp_path: Path) -> None:
    env.destination("nas-example", tmp_path)
    env.fake.backup.backup_modes = ["fips"]
    env.back_up()
    assert [k["status"] for k in env.backups()["copies"]] == ["unchecked"]
    assert len(env.rows(select(PortainerBackup))) == 1
