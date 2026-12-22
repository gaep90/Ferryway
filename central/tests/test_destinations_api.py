"""Destinations through the API with fake rclone and restic programs: step-up on add, change
and delete; the add test (steps, failure, nothing saved); write-only secrets; SFTP host key
confirmation; FTP defaults; roles; repositories; the stack's destination; the supervised rclone
process (stale socket, restart after SIGKILL, no environment in the logs)."""

import json
import os
import signal
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from ferryway_central.api import destinations as destinations_api
from ferryway_central.db.models import AuditEntry
from ferryway_central.db.models_destinations import Destination
from ferryway_central.destinations import supervisor
from tests import fake_tools
from tests.agents import add_node, wait_until
from tests.conftest import PG_URL
from tests.destinations_fixtures import (
    Env,
    add_stack,
    central,
    create_destination,
    link_stack,
    local_form,
)
from tests.helpers import Clock, enrol_user, install_clock, other_client, session_of, step_up

PASSWORD = "test-only-smb-pass-1"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


def rows(env: Env, statement: Any) -> list[Any]:
    with session_of(env.client) as db:
        return db(statement)


def calls(env: Env) -> list[dict[str, Any]]:
    assert env.log is not None
    return [json.loads(line) for line in env.log.read_text().splitlines()]


def smb_form(password: str = PASSWORD) -> dict[str, Any]:
    return {
        "name": "smb-example",
        "kind": "smb",
        "params": {"host": "nas.example.test", "user": "backup", "share": "backup"},
        "secrets": {"password": password},
    }


def test_add_needs_step_up_and_a_passing_test(env: Env) -> None:
    target = env.work / "nas"
    body = local_form(target)
    r = env.client.post("/api/v1/destinations", json=body)
    assert r.status_code == 403 and r.headers["X-Ferryway-Step-Up"] == "required"
    out = create_destination(env, body)
    assert out["kind"] == "local" and out["status"] == "ok" and out["role"] == "primary"
    result = out["last_test_result"]
    assert result["ok"] is True
    names = [s["name"] for s in result["steps"]]
    assert names == ["connect", "write_read_delete", "free_space", "existing_data"]
    assert out["space_free"] is not None and out["space_total"] is not None
    # Probe files are gone, the root exists.
    assert (target / "ferryway").is_dir() and list((target / "ferryway").iterdir()) == []
    wait_until(
        lambda: env.client.get(f"/api/v1/destinations/{out['id']}").json()["process"] == "running"
    )
    entries = rows(env, select(AuditEntry).where(AuditEntry.action == "destination.create"))
    assert entries[-1].outcome == "success" and entries[-1].detail["path"] == str(target)


def test_secondary_refused_and_name_unique(env: Env) -> None:
    body = {**local_form(env.work / "a"), "role": "secondary"}
    r = env.client.post("/api/v1/destinations", json=body, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 422 and r.json()["code"] == "role_not_supported"
    create_destination(env, local_form(env.work / "a"))
    r = env.client.post(
        "/api/v1/destinations",
        json=local_form(env.work / "b"),
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 409 and r.json()["code"] == "name_taken"
    assert len(rows(env, select(Destination))) == 1


def test_failed_test_saves_nothing_and_never_echoes_the_password(env: Env) -> None:
    form = smb_form(fake_tools.WRONG_PASSWORD)
    r = env.client.post(
        "/api/v1/destinations/test", json={k: v for k, v in form.items() if k != "name"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and body["steps"][0]["name"] == "connect"
    assert "***" in body["steps"][0]["message"] and "backup" in body["steps"][0]["message"]
    assert fake_tools.WRONG_PASSWORD not in r.text
    r = env.client.post("/api/v1/destinations", json=form, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 422 and r.json()["code"] == "test_failed"
    assert fake_tools.WRONG_PASSWORD not in r.text
    assert rows(env, select(Destination)) == []
    audit = rows(env, select(AuditEntry).where(AuditEntry.action == "destination.create"))
    assert audit[-1].outcome == "failure" and audit[-1].detail == {"reason": "test_failed"}


def test_secrets_are_write_only(env: Env) -> None:
    out = create_destination(env, smb_form())
    assert out["secrets_set"] == {"password": True}
    assert PASSWORD not in json.dumps(out)
    listed = env.client.get("/api/v1/destinations").text
    assert PASSWORD not in listed
    (row,) = rows(env, select(Destination))
    assert PASSWORD.encode() not in (row.secrets or b"")
    # Change the user only: the stored password is kept (the test passes with it).
    r = env.client.patch(
        f"/api/v1/destinations/{out['id']}",
        json={"params": {"host": "nas.example.test", "user": "backup2", "share": "backup"}},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text
    assert r.json()["params"]["user"] == "backup2"
    passes = [
        e for e in calls(env) if e["tool"] == "rclone" and "RCLONE_CONFIG_DEST_PASS" in e["env"]
    ]
    assert passes and all("RCLONE_CONFIG_DEST_PASS" in e["env"] for e in passes)
    # Nothing of the app's own environment reaches the child.
    assert all(set(e["other_env"]) <= {"PATH", "HOME", "PWD", "LC_CTYPE"} for e in calls(env))
    # A wrong new password is refused by the test and the old one stays.
    r = env.client.patch(
        f"/api/v1/destinations/{out['id']}",
        json={"secrets": {"password": fake_tools.WRONG_PASSWORD}},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "test_failed"
    r = env.client.post(f"/api/v1/destinations/{out['id']}/test")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_patch_and_delete_need_step_up(env: Env) -> None:
    out = create_destination(env, local_form(env.work / "nas"))
    url = f"/api/v1/destinations/{out['id']}"
    assert env.client.patch(url, json={"name": "x"}).status_code == 403
    assert env.client.request("DELETE", url, json={"name": "nas-example"}).status_code == 403
    r = env.client.request(
        "DELETE", url, json={"name": "wrong"}, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
    r = env.client.request(
        "DELETE", url, json={"name": "nas-example"}, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 200
    assert rows(env, select(Destination)) == []
    assert env.runtime.destinations.state(out["id"]) == "stopped"


def test_sftp_host_key_must_be_confirmed(env: Env) -> None:
    form = {
        "kind": "sftp",
        "params": {"host": "192.0.2.30", "user": "backup"},
        "secrets": {"password": PASSWORD},
    }
    r = env.client.post("/api/v1/destinations/test", json=form)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["steps"][0]["name"] == "host_key"
    assert body["host_key"] == fake_tools.HOST_KEY
    assert body["host_key_fingerprint"].startswith("SHA256:")
    # The throw-away configuration is gone.
    pin_calls = [e for e in calls(env) if "--sftp-pin-host-key" in e["argv"]]
    conf = pin_calls[0]["argv"][pin_calls[0]["argv"].index("--config") + 1]
    assert not Path(conf).exists() and not Path(conf).parent.exists()
    r = env.client.post(
        "/api/v1/destinations",
        json={**form, "name": "sftp-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "host_key_required"
    form["params"]["host_keys"] = body["host_key"]  # type: ignore[index]
    out = create_destination(env, {**form, "name": "sftp-example"})
    assert out["params"]["host_keys"] == fake_tools.HOST_KEY
    assert out["last_test_result"]["steps"][0]["name"] == "connect"


def test_ftp_defaults_and_plain_ftp_warning(env: Env) -> None:
    form = {
        "name": "ftp-example",
        "kind": "ftp",
        "params": {"host": "ftp.example.test", "user": "backup"},
        "secrets": {"password": PASSWORD},
    }
    out = create_destination(env, form)
    assert out["params"]["tls"] == "explicit" and out["warnings"] == []
    steps = {s["name"]: s for s in out["last_test_result"]["steps"]}
    assert steps["free_space"]["message"] == "not reported" and steps["free_space"]["ok"]
    assert out["space_free"] is None
    # FTPS: five probe files written (vsftpd TLS 1.3 check D1b).
    rcats = [e for e in calls(env) if e["tool"] == "rclone" and "rcat" in e["argv"]]
    assert len(rcats) == 5
    plain = {**form, "name": "ftp-plain", "params": {**form["params"], "tls": "none"}}
    out = create_destination(env, plain)
    assert out["warnings"] == ["plain_ftp"]


def test_observer_reads_but_cannot_change(env: Env) -> None:
    out = create_destination(env, local_form(env.work / "nas"))
    r = env.client.post(
        "/api/v1/users",
        json={
            "username": "observer-example",
            "password": "observer-pass-12345",
            "role": "observer",
        },
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 201, r.text
    with other_client(env.client, headers={"X-Requested-With": "ferryway"}) as obs:
        secret, _ = enrol_user(obs, env.c, "observer-example", "observer-pass-12345")
        assert obs.get("/api/v1/destinations").status_code == 200
        assert obs.get("/api/v1/repositories").status_code == 200
        assert obs.post("/api/v1/destinations/test", json=local_form(env.work)).status_code == 403
        assert obs.post(f"/api/v1/destinations/{out['id']}/test").status_code == 403
        r = obs.patch(
            f"/api/v1/destinations/{out['id']}", json={"name": "x"}, headers=step_up(env.c, secret)
        )
        assert r.status_code == 403
        r = obs.post(
            "/api/v1/destinations",
            json=local_form(env.work / "obs", name="obs-example"),
            headers=step_up(env.c, secret),
        )
        assert r.status_code == 403
        r = obs.request(
            "DELETE",
            f"/api/v1/destinations/{out['id']}",
            json={"name": "nas-example"},
            headers=step_up(env.c, secret),
        )
        assert r.status_code == 403
        stack = str(uuid.uuid4())
        r = obs.put(f"/api/v1/stacks/{stack}/destination", json={"destination_id": out["id"]})
        assert r.status_code == 403
        assert obs.post("/api/v1/repositories", json={"stack_id": stack}).status_code == 403


def test_repository_creation_and_stack_destination(env: Env) -> None:
    dest = create_destination(env, local_form(env.work / "nas"))
    other = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.status_code == 409 and r.json()["code"] == "stack_has_no_destination"
    link_stack(env, stack_id, dest["id"])
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] is True and body["repository"]["status"] == "ready"
    repo = body["repository"]
    assert repo["path"] == f"repos/{repo['id']}" and repo["repo_version"] == 2
    assert (env.work / "nas" / "ferryway" / "repos" / repo["id"] / "config").is_file()
    # Idempotent: opens the existing repository.
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.json()["created"] is False and r.json()["repository"]["id"] == repo["id"]
    # restic got the password only through its environment.
    restic_calls = [e for e in calls(env) if e["tool"] == "restic"]
    assert all("RESTIC_PASSWORD" in e["env"] for e in restic_calls)
    password = env.runtime.keys.repository_password(uuid.UUID(repo["id"]))
    assert all(password not in " ".join(e["argv"]) for e in restic_calls)
    # A stack whose repository holds no copy changes destination without a choice (with
    # copies: test_destination_change_api.py).
    r = env.client.put(
        f"/api/v1/stacks/{stack_id}/destination", json={"destination_id": other["id"]}
    )
    assert r.status_code == 200 and r.json()["destination_name"] == "nas-2"
    # A destination with repositories cannot be re-rooted.
    r = env.client.patch(
        f"/api/v1/destinations/{dest['id']}",
        json={"root": "elsewhere"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 409 and r.json()["code"] == "destination_has_repositories"
    listed = env.client.get(f"/api/v1/repositories?destination_id={dest['id']}").json()
    assert [x["id"] for x in listed] == [repo["id"]] and listed[0]["stack_name"] == "example"
    assert env.client.get(f"/api/v1/destinations/{dest['id']}").json()["repository_count"] == 1
    # With no stack linked and no copy left it can be removed, its empty repository too.
    r = env.client.request(
        "DELETE",
        f"/api/v1/destinations/{dest['id']}",
        json={"name": "nas-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text
    assert env.client.get(f"/api/v1/repositories?stack_id={stack_id}").json() == []


def test_password_mismatch_is_never_reinitialised(env: Env) -> None:
    dest = create_destination(env, local_form(env.work / "nas"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest["id"])
    repo_id = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)}).json()[
        "repository"
    ]["id"]
    config = env.work / "nas" / "ferryway" / "repos" / repo_id / "config"
    data = json.loads(config.read_text())
    config.write_text(json.dumps({**data, "pw": "0" * 64}))
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.json()["repository"]["status"] == "password_mismatch"
    assert json.loads(config.read_text())["pw"] == "0" * 64
    assert not [e for e in calls(env) if e["tool"] == "restic" and e["argv"][-1:] == ["init"]][1:]


def test_supervisor_removes_stale_socket_and_restarts(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(supervisor, "BACKOFF_MIN", 0.05)
    out = create_destination(env, local_form(env.work / "nas"))
    sup = env.runtime.destinations
    wait_until(lambda: sup.state(uuid.UUID(out["id"])) == "running")
    proc = sup.processes[uuid.UUID(out["id"])]
    sock = proc.socket
    assert sock.exists() and sock.parent == env.settings.rclone_socket_dir
    pid = proc._proc.pid
    os.kill(pid, signal.SIGKILL)  # the socket file stays (D2)
    wait_until(lambda: proc._proc is not None and proc._proc.pid != pid and proc.up, timeout=15)
    assert proc.restarts >= 1
    assert any(r.name.startswith("rclone.nas-example") for r in caplog.records)
    # No environment value in any log line.
    assert all("RCLONE_CONFIG" not in r.getMessage() for r in caplog.records)


def test_disable_stops_and_enable_restarts(env: Env) -> None:
    out = create_destination(env, local_form(env.work / "nas"))
    url = f"/api/v1/destinations/{out['id']}"
    r = env.client.patch(url, json={"enabled": False}, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 200 and r.json()["status"] == "disabled"
    assert r.json()["process"] == "stopped"
    r = env.client.patch(url, json={"enabled": True}, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 200 and r.json()["status"] == "ok"
    wait_until(lambda: env.client.get(url).json()["process"] == "running")


def test_tool_versions(env: Env) -> None:
    r = env.client.get("/api/v1/destinations/tools")
    assert r.json() == {"rclone": "rclone v1.76.1-fake", "restic": "restic 0.20.0-fake"}


def test_existing_data_is_a_warning(env: Env) -> None:
    (env.work / "nas" / "ferryway" / "repos").mkdir(parents=True)
    out = create_destination(env, local_form(env.work / "nas"))
    steps = {s["name"]: s for s in out["last_test_result"]["steps"]}
    assert steps["existing_data"]["warning"] is True and out["last_test_result"]["existing_data"]


S3_KEY_ID = "GKtestonlyexample0001"
S3_SECRET = "test-only-s3-secret-value-0001"  # noqa: S105 - fake test value


def test_no_destination_secret_leaks(
    env: Env, caplog: pytest.LogCaptureFixture, database_url: str
) -> None:
    """Planted credentials never appear in logs, audit entries, API answers or, in clear, in
    the database."""
    caplog.set_level("DEBUG")
    answers = [json.dumps(create_destination(env, smb_form()))]
    s3 = {
        "name": "s3-example",
        "kind": "s3",
        "params": {
            "provider": "Other",
            "endpoint": "http://198.51.100.7:3900",
            "bucket": "bucket-a",
        },
        "secrets": {"access_key_id": S3_KEY_ID, "secret_access_key": S3_SECRET},
    }
    answers.append(json.dumps(create_destination(env, s3)))
    bad = smb_form(fake_tools.WRONG_PASSWORD) | {"name": "smb-bad"}
    answers.append(
        env.client.post(
            "/api/v1/destinations", json=bad, headers=step_up(env.c, env.admin.secret)
        ).text
    )
    answers.append(env.client.get("/api/v1/destinations").text)
    for d in env.client.get("/api/v1/destinations").json():
        answers.append(env.client.post(f"/api/v1/destinations/{d['id']}/test").text)
    answers.append(env.client.get("/api/v1/audit").text)
    secrets = [PASSWORD, S3_SECRET, fake_tools.WRONG_PASSWORD]
    logs = "\n".join(r.getMessage() for r in caplog.records)
    audit = json.dumps([e.detail for e in rows(env, select(AuditEntry))])
    with session_of(env.client) as db:
        stored = b"".join(row.secrets or b"" for row in db(select(Destination)))
    for value in secrets:
        assert value not in logs
        assert value not in audit
        assert all(value not in a for a in answers)
        assert value.encode() not in stored
    assert S3_KEY_ID not in logs and S3_KEY_ID not in "".join(answers)
    if database_url.startswith("sqlite"):
        raw = Path(database_url.split("///", 1)[1]).read_bytes()
        for value in [*secrets, S3_KEY_ID]:
            assert value.encode() not in raw


def test_supervisor_survives_a_start_error(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected error while starting rclone (here: the socket directory cannot be made)
    is retried with backoff instead of ending the supervision."""
    monkeypatch.setattr(supervisor, "BACKOFF_MIN", 0.05)
    out = create_destination(env, local_form(env.work / "nas"))
    proc = env.runtime.destinations.processes[uuid.UUID(out["id"])]
    wait_until(lambda: proc.up)
    calls = {"n": 0}
    real = supervisor.RcloneProcess._attempt

    async def flaky(self: Any) -> list[str]:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OSError("socket directory not writable")
        return await real(self)

    monkeypatch.setattr(supervisor.RcloneProcess, "_attempt", flaky)
    os.kill(proc._proc.pid, signal.SIGKILL)
    wait_until(lambda: calls["n"] >= 3 and proc.up, timeout=15)
    assert not proc._task.done()


def test_destination_used_only_by_a_removed_stack_can_be_deleted(env: Env) -> None:
    dest = create_destination(env, local_form(env.work / "nas"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest["id"])
    url = f"/api/v1/destinations/{dest['id']}"
    r = env.client.request(
        "DELETE", url, json={"name": "nas-example"}, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 409 and r.json()["code"] == "destination_has_stacks"

    async def remove_stack() -> None:
        from ferryway_central.clock import utcnow
        from ferryway_central.db.models import Stack

        async with env.runtime.session_factory() as db:
            stack = await db.get(Stack, stack_id)
            assert stack is not None
            stack.deleted_at = utcnow()
            await db.commit()

    env.call(remove_stack)
    assert env.client.get(url).json()["stack_count"] == 0
    r = env.client.request(
        "DELETE", url, json={"name": "nas-example"}, headers=step_up(env.c, env.admin.secret)
    )
    assert r.status_code == 200, r.text


def test_pinned_fingerprint_is_reported(env: Env) -> None:
    from ferryway_central.destinations import kinds

    form = {
        "name": "sftp-example",
        "kind": "sftp",
        "params": {"host": "192.0.2.30", "user": "backup", "host_keys": fake_tools.HOST_KEY},
        "secrets": {"password": PASSWORD},
    }
    out = create_destination(env, form)
    assert out["host_key_fingerprint"] == kinds.parse_host_key(fake_tools.HOST_KEY)[1]
    assert out["last_test_result"]["host_key_fingerprint"] is None


def test_new_pinned_key_needs_the_password_again(env: Env) -> None:
    import base64
    import struct

    form = {
        "name": "sftp-pin-example",
        "kind": "sftp",
        "params": {"host": "192.0.2.31", "user": "backup", "host_keys": fake_tools.HOST_KEY},
        "secrets": {"password": PASSWORD},
    }
    out = create_destination(env, form)
    algo = b"ssh-ed25519"
    blob = struct.pack(">I", len(algo)) + algo + struct.pack(">I", 32) + bytes(range(32, 64))
    other = "ssh-ed25519 " + base64.b64encode(blob).decode()
    url = f"/api/v1/destinations/{out['id']}"
    repinned = {"params": {**form["params"], "host_keys": other}}
    # The stored password never goes to the server that matches the new key...
    r = env.client.patch(url, json=repinned, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 422 and r.json()["code"] == "secrets_required"
    assert env.client.get(url).json()["params"]["host_keys"] == fake_tools.HOST_KEY
    # ...unless the admin types it again; then the connection test runs (and here fails: the
    # fake server still presents the old key).
    r = env.client.patch(
        url,
        json={**repinned, "secrets": {"password": PASSWORD}},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 422 and r.json()["code"] == "test_failed", r.text


def _ensure(env: Env, stack_id: uuid.UUID) -> dict[str, Any]:
    r = env.client.post("/api/v1/repositories", json={"stack_id": str(stack_id)})
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _inits(env: Env) -> int:
    return len([e for e in calls(env) if e["tool"] == "restic" and e["argv"][-1:] == ["init"]])


def test_initialised_repository_is_never_created_again(env: Env) -> None:
    """A repository that disappears (unmounted share, moved folder) or is replaced by another
    one is marked missing, never initialised again (review finding: silent fresh repository)."""
    dest = create_destination(env, local_form(env.work / "nas"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest["id"])
    first = _ensure(env, stack_id)["repository"]
    restic_id = first["restic_id"]
    assert first["status"] == "ready" and restic_id and _inits(env) == 1
    folder = env.work / "nas" / "ferryway" / "repos" / first["id"]
    folder.rename(folder.with_name("moved-away"))
    body = _ensure(env, stack_id)
    assert body["created"] is False and body["repository"]["status"] == "missing"
    assert body["repository"]["restic_id"] == restic_id and "no longer found" in body["message"]
    assert not folder.exists() and _inits(env) == 1
    folder.with_name("moved-away").rename(folder)
    assert _ensure(env, stack_id)["repository"]["status"] == "ready"
    # Another repository at the same path (another id) is not adopted.
    config = folder / "config"
    config.write_text(json.dumps({**json.loads(config.read_text()), "id": "cd" * 32}))
    body = _ensure(env, stack_id)
    assert body["repository"]["status"] == "missing"
    assert body["repository"]["restic_id"] == restic_id and _inits(env) == 1


def test_check_failed_is_kept_when_the_repository_opens(env: Env) -> None:
    from ferryway_central.destinations import repositories

    dest = create_destination(env, local_form(env.work / "nas"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest["id"])
    repo_id = uuid.UUID(_ensure(env, stack_id)["repository"]["id"])
    env.call(repositories.record_check, env.runtime, repo_id, False, "pack damaged")
    assert _ensure(env, stack_id)["repository"]["status"] == "check_failed"
    # A failed open in between does not erase the mark.
    folder = env.work / "nas" / "ferryway" / "repos" / str(repo_id)
    folder.rename(folder.with_name("moved-away"))
    body = _ensure(env, stack_id)["repository"]
    assert body["status"] == "missing" and body["last_check_result"]["ok"] is False
    folder.with_name("moved-away").rename(folder)
    body = _ensure(env, stack_id)["repository"]
    assert body["status"] == "check_failed" and "ensure" not in body["last_check_result"]
    env.call(repositories.record_check, env.runtime, repo_id, True, "no errors were found")
    assert _ensure(env, stack_id)["repository"]["status"] == "ready"


def test_observers_get_no_server_messages(env: Env) -> None:
    form = smb_form()
    out = create_destination(env, form)
    # rclone's readiness comes first: a readiness observed after the test would rightly win.
    sup = env.runtime.destinations
    wait_until(lambda: sup.state(uuid.UUID(out["id"])) == "running")
    # A failing saved test leaves a server message (with the user name) on the destination.
    env.call(_set_wrong_password, env, out["id"])
    r = env.client.post(f"/api/v1/destinations/{out['id']}/test")
    assert r.json()["ok"] is False
    admin_view = env.client.get(f"/api/v1/destinations/{out['id']}").json()
    assert admin_view["last_error"] and admin_view["last_test_result"]["steps"][0]["message"]
    r = env.client.post(
        "/api/v1/users",
        json={
            "username": "observer-example",
            "password": "observer-pass-12345",
            "role": "observer",
        },
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 201, r.text
    with other_client(env.client, headers={"X-Requested-With": "ferryway"}) as obs:
        enrol_user(obs, env.c, "observer-example", "observer-pass-12345")
        seen = obs.get(f"/api/v1/destinations/{out['id']}").json()
        assert seen["last_error"] is None
        assert all(st["message"] is None for st in seen["last_test_result"]["steps"])
        assert seen["last_test_result"]["ok"] is False


def test_readiness_observed_before_a_test_keeps_its_result(env: Env) -> None:
    """rclone's "up" callback, delayed past a failed test, leaves the newer result in place;
    a readiness observed after the test still clears it."""
    out = create_destination(env, smb_form())
    dest_id = uuid.UUID(out["id"])
    sup = env.runtime.destinations
    wait_until(lambda: sup.state(dest_id) == "running")
    seen = sup.tests_recorded(dest_id)  # what a readiness observed now notes
    env.call(_set_wrong_password, env, out["id"])
    assert env.client.post(f"/api/v1/destinations/{out['id']}/test").json()["ok"] is False
    assert sup.tests_recorded(dest_id) == seen + 1
    env.call(sup._set_state, dest_id, True, None, seen)  # the delayed callback runs now
    view = env.client.get(f"/api/v1/destinations/{out['id']}").json()
    assert view["status"] == "failing" and view["last_error"]
    env.call(sup._set_state, dest_id, True, None, sup.tests_recorded(dest_id))
    view = env.client.get(f"/api/v1/destinations/{out['id']}").json()
    assert view["status"] == "ok" and view["last_error"] is None


def test_a_delayed_readiness_callback_leaves_a_newer_test_result(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The order of the intermittent failure, forced through the real callback: rclone is
    ready, its "up" write is held back, a failing test is stored, then the write runs."""
    import asyncio
    import threading

    entered, released, done = threading.Event(), threading.Event(), threading.Event()
    real = supervisor.RcloneSupervisor._set_state

    async def held_back(self: Any, destination_id: uuid.UUID, up: bool, *args: Any) -> None:
        first = up and not entered.is_set()
        if first:
            entered.set()
            while not released.is_set():
                await asyncio.sleep(0.01)
        try:
            await real(self, destination_id, up, *args)
        finally:
            if first:
                done.set()

    monkeypatch.setattr(supervisor.RcloneSupervisor, "_set_state", held_back)
    out = create_destination(env, smb_form())
    wait_until(entered.is_set)
    env.call(_set_wrong_password, env, out["id"])
    assert env.client.post(f"/api/v1/destinations/{out['id']}/test").json()["ok"] is False
    released.set()
    wait_until(done.is_set)
    view = env.client.get(f"/api/v1/destinations/{out['id']}").json()
    assert view["status"] == "failing" and view["last_error"]


async def _set_wrong_password(env: Env, destination_id: str) -> None:
    from ferryway_central.destinations import kinds, store

    async with env.runtime.session_factory() as db:
        row = await db.get(Destination, uuid.UUID(destination_id))
        assert row is not None
        current = store.settings_of(env.runtime.keys, row)
        s = kinds.validate(
            row.kind,
            row.root,
            row.params,
            {"password": fake_tools.WRONG_PASSWORD},
            stored_secrets=current.secrets,
        )
        store.apply(env.runtime.keys, row, s)
        await db.commit()


def _smb_with_repository(env: Env) -> tuple[dict[str, Any], str]:
    out = create_destination(env, smb_form())
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, out["id"])
    repo = _ensure(env, stack_id)["repository"]
    assert repo["status"] == "ready"
    return out, repo["id"]


def test_changes_that_would_move_repositories_are_refused(env: Env) -> None:
    out, _repo = _smb_with_repository(env)
    url = f"/api/v1/destinations/{out['id']}"
    params = {"host": "nas.example.test", "user": "backup", "share": "backup"}

    def patch(body: dict[str, Any]) -> Any:
        return env.client.patch(url, json=body, headers=step_up(env.c, env.admin.secret))

    # The share is part of every repository's path: frozen.
    r = patch({"params": {**params, "share": "other"}})
    assert r.status_code == 409 and r.json()["code"] == "destination_has_repositories"
    # Another host: the stored password is not replayed there.
    r = patch({"params": {**params, "host": "192.0.2.40"}})
    assert r.status_code == 422 and r.json()["code"] == "secrets_required"
    # With the password typed again, the repositories are not found there: nothing saved.
    r = patch({"params": {**params, "host": "192.0.2.40"}, "secrets": {"password": PASSWORD}})
    assert r.status_code == 409 and r.json()["code"] == "repositories_not_found"
    assert env.client.get(url).json()["params"]["host"] == "nas.example.test"
    # A change where the repositories still open is saved (the fake ignores the user name).
    r = patch({"params": {**params, "user": "backup2"}})
    assert r.status_code == 200, r.text
    audit = rows(env, select(AuditEntry).where(AuditEntry.action == "destination.update"))
    assert [e.detail.get("reason") for e in audit[-4:-1]] == [
        "destination_has_repositories",
        "secrets_required",
        "repositories_not_found",
    ]


def test_ftp_transport_change_needs_the_password_again(env: Env) -> None:
    form = {
        "name": "ftp-example",
        "kind": "ftp",
        "params": {"host": "ftp.example.test", "user": "backup"},
        "secrets": {"password": PASSWORD},
    }
    out = create_destination(env, form)
    url = f"/api/v1/destinations/{out['id']}"
    plain = {"params": {**form["params"], "tls": "none"}}
    r = env.client.patch(url, json=plain, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 422 and r.json()["code"] == "secrets_required"
    r = env.client.patch(
        url,
        json={**plain, "secrets": {"password": PASSWORD}},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200 and r.json()["warnings"] == ["plain_ftp"]


def test_plain_http_s3_is_a_warning(env: Env) -> None:
    body = {
        "name": "s3-example",
        "kind": "s3",
        "params": {
            "provider": "Other",
            "endpoint": "http://198.51.100.7:3900",
            "bucket": "bucket-a",
        },
        "secrets": {"access_key_id": S3_KEY_ID, "secret_access_key": S3_SECRET},
    }
    assert create_destination(env, body)["warnings"] == ["plain_s3"]
    tls_params = {**body["params"], "endpoint": "https://s3.example.test"}
    https = {**body, "name": "s3-tls", "params": tls_params}
    assert create_destination(env, https)["warnings"] == []


def test_local_path_may_not_overlap_the_central(env: Env) -> None:
    for path, root in (
        (env.settings.data_dir, "ferryway"),
        (env.settings.restic_cache_dir.parent, "cache"),
        (env.settings.rclone_socket_dir, "ferryway"),
        (env.settings.data_dir.parent, "ferryway-parent"),
    ):
        form = local_form(path, root=root)
        if path == env.settings.data_dir.parent:
            form = local_form(Path("/"), root=str(env.settings.data_dir.parent).strip("/"))
        r = env.client.post(
            "/api/v1/destinations", json=form, headers=step_up(env.c, env.admin.secret)
        )
        assert r.status_code == 422 and r.json()["code"] == "path_reserved", (path, r.text)
        r = env.client.post(
            "/api/v1/destinations/test", json={k: v for k, v in form.items() if k != "name"}
        )
        assert r.status_code == 422 and r.json()["code"] == "path_reserved"
    assert rows(env, select(Destination)) == []


def test_ready_timeout_counts_as_down(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """An rclone that runs but never answers is killed and restarted, and the destination
    becomes failing after FAILING_AFTER."""
    monkeypatch.setattr(supervisor, "BACKOFF_MIN", 0.05)
    monkeypatch.setattr(supervisor, "READY_TIMEOUT", 0.5)
    monkeypatch.setattr(supervisor, "FAILING_AFTER", 1.0)

    async def silent(path: Path, timeout: float = 2.0) -> bool:
        return False

    monkeypatch.setattr(supervisor, "socket_answers", silent)
    out = create_destination(env, local_form(env.work / "nas"))
    url = f"/api/v1/destinations/{out['id']}"
    proc = env.runtime.destinations.processes[uuid.UUID(out["id"])]
    wait_until(lambda: proc.restarts >= 2, timeout=15)
    wait_until(lambda: env.client.get(url).json()["status"] == "failing", timeout=15)
    body = env.client.get(url).json()
    assert body["process"] == "starting" and "did not answer" in body["last_error"]


def test_space_read_error_keeps_the_last_values(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from ferryway_central.destinations import probe

    out = create_destination(env, local_form(env.work / "nas"))
    before = env.client.get(f"/api/v1/destinations/{out['id']}").json()
    assert before["space_free"] is not None

    async def broken(tools: Any, r: Any) -> tuple[None, str]:
        return None, "couldn't connect"

    monkeypatch.setattr(probe, "free_space", broken)
    env.call(env.runtime.destinations.refresh_space, uuid.UUID(out["id"]))
    after = env.client.get(f"/api/v1/destinations/{out['id']}").json()
    assert after["space_free"] == before["space_free"] and after["space_at"] == before["space_at"]

    async def unsupported(tools: Any, r: Any) -> tuple[None, str]:
        return None, "not reported"

    monkeypatch.setattr(probe, "free_space", unsupported)
    env.call(env.runtime.destinations.refresh_space, uuid.UUID(out["id"]))
    assert env.client.get(f"/api/v1/destinations/{out['id']}").json()["space_free"] is None


def test_pump_survives_an_over_long_log_line(env: Env) -> None:
    """A log line over the reader's limit is dropped and the stream keeps draining."""
    import asyncio

    async def go() -> list[str]:
        proc = supervisor.RcloneProcess(
            env.runtime.destinations.tools, uuid.uuid4(), "pump-example", None, None
        )
        reader = asyncio.StreamReader(limit=64)
        reader.feed_data(b"x" * 500 + b"\n")
        reader.feed_data(json.dumps({"level": "error", "msg": "after the long line"}).encode())
        reader.feed_data(b"\n")
        reader.feed_eof()
        return await proc._pump(reader, [])

    assert env.call(go) == ["after the long line"]


def test_an_emptied_destination_is_removed_once_nothing_is_left_on_it(env: Env) -> None:
    """Owner decision of 11 Dec, read conservatively: no linked stack and no copy left (live or
    not settled yet), even when it once held a repository; nothing may still write to it."""
    from datetime import timedelta

    from sqlalchemy import delete, update

    from ferryway_central.db.models import Operation
    from ferryway_central.db.models_alerts import Alert
    from ferryway_central.db.models_destinations import Repository
    from ferryway_central.db.models_maintenance import UnknownSnapshot
    from ferryway_central.db.models_operations import BackupCopy, ResourceLock

    dest = create_destination(env, local_form(env.work / "nas"))
    other = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest["id"])
    repo_id = uuid.UUID(_ensure(env, stack_id)["repository"]["id"])
    r = env.client.put(
        f"/api/v1/stacks/{stack_id}/destination", json={"destination_id": other["id"]}
    )
    assert r.status_code == 200, r.text
    copy_id, backup_id = uuid.uuid4(), uuid.uuid4()

    async def seed() -> None:
        async with env.runtime.session_factory() as db:
            db.add(
                Operation(
                    id=backup_id,
                    type="backup",
                    node_id=uuid.UUID(node.node_id),
                    stack_id=stack_id,
                    status="running",
                    requested_by="system",
                    deadline_at=env.c.now + timedelta(hours=1),
                    repository_id=repo_id,
                )
            )
            db.add(
                BackupCopy(
                    id=copy_id,
                    stack_id=stack_id,
                    repository_id=repo_id,
                    kind="manual",
                    data_snapshot_id="a" * 64,
                    status="forget_pending",
                )
            )
            # The new repository of a failed move is left "to verify" with its alert open.
            db.add(
                Alert(
                    event="integrity_check_failed",
                    severity="high",
                    key=f"repository:{repo_id}",
                )
            )
            await db.commit()

    async def change(statement: Any) -> None:
        async with env.runtime.session_factory() as db:
            await db.execute(statement)
            await db.commit()

    def delete_it() -> Any:
        return env.client.request(
            "DELETE",
            f"/api/v1/destinations/{dest['id']}",
            json={"name": "nas-example"},
            headers=step_up(env.c, env.admin.secret),
        )

    def refused(code: str) -> None:
        r = delete_it()
        assert r.status_code == 409 and r.json()["code"] == code, r.text

    env.call(seed)
    # A copy chosen for removal (the forget may not have run) or missing (the repository may
    # list it again) is not settled.
    refused("destination_has_copies")
    env.call(change, update(BackupCopy).values(status="missing"))
    refused("destination_has_copies")
    env.call(change, update(BackupCopy).values(status="forgotten"))
    # A snapshot the catalog does not know, acknowledged or not, is still there.

    async def unknown() -> None:
        async with env.runtime.session_factory() as db:
            db.add(UnknownSnapshot(repository_id=repo_id, snapshot_id="b" * 64))
            await db.commit()

    env.call(unknown)
    refused("destination_has_copies")
    env.call(change, update(UnknownSnapshot).values(gone_at=env.c.now))
    # Work that may still write there: a backup bound to the repository, a lock row on it,
    # a destination change towards it.
    refused("destination_in_use")
    env.call(change, update(Operation).where(Operation.id == backup_id).values(status="succeeded"))

    async def lock_and_move() -> uuid.UUID:
        async with env.runtime.session_factory() as db:
            move = Operation(
                type="destination.change",
                stack_id=stack_id,
                status="running",
                requested_by="test",
                deadline_at=env.c.now + timedelta(hours=1),
                params={"from_destination_id": other["id"], "to_destination_id": dest["id"]},
            )
            db.add(move)
            await db.flush()
            db.add(
                ResourceLock(
                    resource_type="repository",
                    resource_id=repo_id,
                    operation_id=move.id,
                    mode="exclusive",
                )
            )
            await db.commit()
            return move.id

    move_id = env.call(lock_and_move)
    refused("destination_in_use")
    env.call(change, delete(ResourceLock))
    refused("destination_in_use")  # the change still names it
    env.call(change, update(Operation).where(Operation.id == move_id).values(status="failed"))

    r = delete_it()
    assert r.status_code == 200, r.text
    # The repository row and the history of its removed copies go with it; the operations stay.
    assert rows(env, select(Repository).where(Repository.id == repo_id)) == []
    assert rows(env, select(BackupCopy).where(BackupCopy.id == copy_id)) == []
    assert rows(env, select(UnknownSnapshot)) == []
    (alert,) = rows(env, select(Alert).where(Alert.key == f"repository:{repo_id}"))
    assert alert.status == "closed" and alert.closed_by == "gone"
    backup = rows(env, select(Operation).where(Operation.id == backup_id))[0]
    assert backup.status == "succeeded" and backup.repository_id is None
    audit = rows(env, select(AuditEntry).where(AuditEntry.action == "destination.delete"))
    assert [e.outcome for e in audit][-1] == "success"
    assert [e.detail.get("reason") for e in audit][:-1] == [
        "destination_has_copies",
        "destination_has_copies",
        "destination_has_copies",
        "destination_in_use",
        "destination_in_use",
        "destination_in_use",
    ]


def test_an_unreachable_destination_is_removed_from_the_catalog(env: Env) -> None:
    """Owner decisions of 15 and 17 Dec: a destination leaves the catalog only once disabled (a
    failing one is disabled by hand first, also with copies and stacks on it), with every copy
    row of its repositories (any state), its unknown snapshots and its repositories, then goes
    itself. Nothing on it is read or written. Admins only, typed name, step-up code, audited;
    refused while a stack is linked to it or work uses it."""
    from datetime import timedelta

    from sqlalchemy import delete, update

    from ferryway_central.db.models import Operation
    from ferryway_central.db.models_alerts import Alert
    from ferryway_central.db.models_destinations import Repository, StackDestination
    from ferryway_central.db.models_maintenance import UnknownSnapshot
    from ferryway_central.db.models_operations import BackupCopy, ResourceLock
    from ferryway_central.db.models_restore import Restore

    nas = env.work / "nas"
    dest = create_destination(env, local_form(nas))
    other = create_destination(env, local_form(env.work / "nas2", name="nas-2"))
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    link_stack(env, stack_id, dest["id"])
    repo_id = uuid.UUID(_ensure(env, stack_id)["repository"]["id"])
    copies = {s: uuid.uuid4() for s in ("ok", "forget_pending", "missing", "forgotten")}
    backup_id, restore_op_id = uuid.uuid4(), uuid.uuid4()
    url = f"/api/v1/destinations/{dest['id']}/forget"

    async def seed() -> None:
        async with env.runtime.session_factory() as db:
            db.add(
                Operation(
                    id=backup_id,
                    type="backup",
                    node_id=uuid.UUID(node.node_id),
                    stack_id=stack_id,
                    status="running",
                    requested_by="system",
                    deadline_at=env.c.now + timedelta(hours=1),
                    repository_id=repo_id,
                )
            )
            for n, (status, copy_id) in enumerate(copies.items()):
                db.add(
                    BackupCopy(
                        id=copy_id,
                        stack_id=stack_id,
                        repository_id=repo_id,
                        kind="manual",
                        data_snapshot_id=str(n) * 64,
                        status=status,
                        pinned=status == "ok",
                    )
                )
            db.add(UnknownSnapshot(repository_id=repo_id, snapshot_id="e" * 64))
            for key, event in (
                (f"repository:{repo_id}", "integrity_check_failed"),
                (f"repository:{repo_id}:snapshot:{'e' * 64}", "unknown_copy"),
                (f"destination:{dest['id']}", "destination_almost_full"),
                (f"catalog:{dest['id']}", "catalog_copy_failed"),
                (f"destination:{other['id']}", "destination_almost_full"),
            ):
                db.add(Alert(event=event, severity="high", key=key))
            await db.commit()

    async def seed_restore() -> None:
        async with env.runtime.session_factory() as db:
            # A started restore of a copy there, waiting with its locks released: its parent
            # operation names no repository.
            db.add(
                Operation(
                    id=restore_op_id,
                    type="restore",
                    stack_id=stack_id,
                    status="running",
                    requested_by="test",
                    deadline_at=env.c.now + timedelta(hours=1),
                )
            )
            await db.flush()
            db.add(
                Restore(
                    state="started",
                    mode="new_volumes",
                    stack_id=stack_id,
                    copy_id=copies["ok"],
                    repository_id=repo_id,
                    data_snapshot_id="0" * 64,
                    target_node_id=uuid.UUID(node.node_id),
                    operation_id=restore_op_id,
                    created_by="test",
                    expires_at=env.c.now + timedelta(hours=1),
                )
            )
            await db.commit()

    async def change(statement: Any) -> None:
        async with env.runtime.session_factory() as db:
            await db.execute(statement)
            await db.commit()

    def forget(name: str = "nas-example", code: bool = True) -> Any:
        headers = step_up(env.c, env.admin.secret) if code else {}
        return env.client.post(url, json={"name": name}, headers=headers)

    def refused(code: str, status: int = 409) -> None:
        r = forget()
        assert r.status_code == status and r.json()["code"] == code, r.text

    env.call(seed)
    tree = sorted(str(p.relative_to(nas)) for p in nas.rglob("*"))
    restic_calls = len([e for e in calls(env) if e["tool"] == "restic"])

    # Step-up, typed name, admins only.
    r = forget(code=False)
    assert r.status_code == 403 and r.headers["X-Ferryway-Step-Up"] == "required"
    r = forget(name="nas-examplE")
    assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
    r = env.client.post(
        "/api/v1/users",
        json={
            "username": "observer-example",
            "password": "observer-pass-12345",
            "role": "observer",
        },
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 201, r.text
    with other_client(env.client, headers={"X-Requested-With": "ferryway"}) as obs:
        secret, _ = enrol_user(obs, env.c, "observer-example", "observer-pass-12345")
        r = obs.post(url, json={"name": "nas-example"}, headers=step_up(env.c, secret))
        assert r.status_code == 403
    # Only a disabled destination: neither a working one nor a failing one.
    refused("destination_not_disabled")
    env.call(
        change,
        update(Destination)
        .where(Destination.id == uuid.UUID(dest["id"]))
        .values(status="failing", last_error="unreachable"),
    )
    refused("destination_not_disabled")
    # A failing destination can be disabled with copies on it and a stack linked to it.
    r = env.client.patch(
        f"/api/v1/destinations/{dest['id']}",
        json={"enabled": False},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text
    assert (r.json()["enabled"], r.json()["status"]) == (False, "disabled")
    refused("destination_has_stacks")
    # The stack moves on keeping its copies on the disabled destination: nothing is read
    # there, the copies are forgotten with it.
    r = env.client.put(
        f"/api/v1/stacks/{stack_id}/destination",
        json={"destination_id": other["id"], "keep_copies": True},
    )
    assert r.status_code == 200, r.text
    (link,) = rows(env, select(StackDestination).where(StackDestination.stack_id == stack_id))
    assert str(link.destination_id) == other["id"]
    # Work that may still use it: a backup bound to the repository, a started restore of one
    # of its copies, a lock row, a destination change from it.
    refused("destination_in_use")
    env.call(change, update(Operation).where(Operation.id == backup_id).values(status="failed"))
    env.call(seed_restore)
    refused("destination_in_use")
    env.call(change, update(Operation).where(Operation.id == restore_op_id).values(status="failed"))

    async def lock_and_move() -> uuid.UUID:
        async with env.runtime.session_factory() as db:
            move = Operation(
                type="destination.change",
                stack_id=stack_id,
                status="running",
                requested_by="test",
                deadline_at=env.c.now + timedelta(hours=1),
                params={"from_destination_id": dest["id"], "to_destination_id": other["id"]},
            )
            db.add(move)
            await db.flush()
            db.add(
                ResourceLock(
                    resource_type="repository",
                    resource_id=repo_id,
                    operation_id=move.id,
                    mode="exclusive",
                )
            )
            await db.commit()
            return move.id

    move_id = env.call(lock_and_move)
    refused("destination_in_use")
    env.call(change, delete(ResourceLock))
    refused("destination_in_use")  # the change still names it
    env.call(change, update(Operation).where(Operation.id == move_id).values(status="failed"))
    # Everything refused so far left the catalog as it was.
    assert len(rows(env, select(BackupCopy))) == 4

    r = forget()
    assert r.status_code == 200, r.text
    assert r.json() == {
        "id": dest["id"],
        "name": "nas-example",
        "repositories": 1,
        "copies": 3,  # ok, forget_pending, missing: the forgotten history row is not counted
        "unknown_snapshots": 1,
    }
    assert rows(env, select(Destination).where(Destination.id == uuid.UUID(dest["id"]))) == []
    assert rows(env, select(Repository).where(Repository.id == repo_id)) == []
    assert rows(env, select(BackupCopy)) == []
    assert rows(env, select(UnknownSnapshot)) == []
    # Operations and restores stay as history, without their link.
    backup = rows(env, select(Operation).where(Operation.id == backup_id))[0]
    assert backup.status == "failed" and backup.repository_id is None
    (restore,) = rows(env, select(Restore))
    assert restore.copy_id is None
    # Its open alerts close as gone; another destination's stay open.
    for alert in rows(env, select(Alert)):
        if alert.key == f"destination:{other['id']}":
            assert alert.status == "open"
        else:
            assert (alert.status, alert.closed_by) == ("closed", "gone"), alert.key
    # The destination was neither read nor written.
    assert sorted(str(p.relative_to(nas)) for p in nas.rglob("*")) == tree
    assert len([e for e in calls(env) if e["tool"] == "restic"]) == restic_calls
    audit = rows(env, select(AuditEntry).where(AuditEntry.action == "destination.forget"))
    assert audit[-1].outcome == "success"
    assert audit[-1].detail == {
        "name": "nas-example",
        "repositories": 1,
        "copies": 3,  # ok, forget_pending, missing: the forgotten history row is not counted
        "unknown_snapshots": 1,
    }
    assert [e.detail.get("reason") for e in audit][:-1] == [
        "name_mismatch",
        "destination_not_disabled",
        "destination_not_disabled",
        "destination_has_stacks",
        "destination_in_use",
        "destination_in_use",
        "destination_in_use",
        "destination_in_use",
    ]
    assert forget().status_code == 404


def test_a_destination_with_settings_no_longer_accepted_can_be_disabled(env: Env) -> None:
    """A folder reserved since it was saved (the central's own folders changed) refuses an edit,
    but never the disable that "Remove from catalog" needs first."""
    from sqlalchemy import update

    dest = create_destination(env, local_form(env.work / "nas"))

    async def reserve() -> None:
        async with env.runtime.session_factory() as db:
            await db.execute(
                update(Destination)
                .where(Destination.id == uuid.UUID(dest["id"]))
                .values(params={"path": str(env.settings.data_dir)}, status="failing")
            )
            await db.commit()

    env.call(reserve)
    url = f"/api/v1/destinations/{dest['id']}"

    def patch(body: dict[str, Any]) -> Any:
        return env.client.patch(url, json=body, headers=step_up(env.c, env.admin.secret))

    for body in ({"name": "nas-new"}, {"enabled": False, "name": "nas-new"}):
        r = patch(body)
        assert r.status_code == 422 and r.json()["code"] == "path_reserved", r.text
    r = patch({"enabled": False})
    assert r.status_code == 200 and r.json()["status"] == "disabled", r.text
    r = patch({"enabled": True})
    assert r.status_code == 422 and r.json()["code"] == "path_reserved", r.text
    r = env.client.post(
        f"{url}/forget",
        json={"name": "nas-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text


def test_a_disabled_destination_without_repositories_is_removed_from_the_catalog(
    env: Env,
) -> None:
    """A disabled destination may be reachable: it is the administrator's choice to retire it."""
    dest = create_destination(env, local_form(env.work / "nas"))
    r = env.client.patch(
        f"/api/v1/destinations/{dest['id']}",
        json={"enabled": False},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text
    r = env.client.post(
        f"/api/v1/destinations/{dest['id']}/forget",
        json={"name": "nas-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert r.status_code == 200, r.text
    assert r.json()["repositories"] == 0 and r.json()["copies"] == 0
    assert env.client.get("/api/v1/destinations").json() == []


@pytest.mark.skipif(not PG_URL, reason="SQLite runs one writing request at a time")
def test_a_destination_enabled_meanwhile_is_not_removed_from_the_catalog(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another administrator enables it after the removal read the row: the removal looks at
    the row again once it holds it."""
    dest = create_destination(env, local_form(env.work / "nas"))
    url = f"/api/v1/destinations/{dest['id']}"
    r = env.client.patch(url, json={"enabled": False}, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 200, r.text
    locked = destinations_api._locked_repositories

    async def enabled_first(db: Any, row: Destination) -> list[uuid.UUID]:
        async with env.runtime.session_factory() as other:
            other_row = await other.get(Destination, row.id)
            assert other_row is not None
            other_row.enabled = True
            await other.commit()
        return await locked(db, row)

    monkeypatch.setattr(destinations_api, "_locked_repositories", enabled_first)
    r = env.client.post(
        f"{url}/forget",
        json={"name": "nas-example"},
        headers=step_up(env.c, env.admin.secret),
    )
    assert (r.status_code, r.json().get("code")) == (409, "destination_not_disabled"), r.text
    assert [d["enabled"] for d in env.client.get("/api/v1/destinations").json()] == [True]


def test_a_change_of_a_destination_removed_meanwhile_is_not_found(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The destination goes while the change's test runs: a 404, nothing saved."""
    dest = create_destination(env, local_form(env.work / "nas"))
    url = f"/api/v1/destinations/{dest['id']}"
    r = env.client.patch(url, json={"enabled": False}, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 200, r.text
    tested = destinations_api.probe.probe

    async def removed_first(*args: Any) -> Any:
        async with env.runtime.session_factory() as other:
            row = await other.get(Destination, uuid.UUID(dest["id"]))
            await other.delete(row)
            await other.commit()
        return await tested(*args)

    monkeypatch.setattr(destinations_api.probe, "probe", removed_first)
    r = env.client.patch(url, json={"enabled": True}, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 404, r.text
    assert env.client.get("/api/v1/destinations").json() == []
