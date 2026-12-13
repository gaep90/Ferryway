"""Secrets suite (P17): representative flows run with invented secret values (canaries), then
every place a secret could surface is scanned with :mod:`tests.leak_scan`: API answers
(status, headers, body) and access-log request lines, log records formatted with their
tracebacks, the process's standard streams, audit rows and exports, alert and delivery rows,
operation, restore and round rows, every database column and the raw SQLite file, the
catalog export, the fake tools' argument log and what external receivers got.

A canary may appear only where its purpose puts it: a channel's own token in the request
that channel sends, a ping URL in the ping request. Each flow also checks that every canary
reached its consumer, so a clean scan is never the result of a flow that did nothing.
"""

import base64
import functools
import logging
import socket
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.config import Settings
from ferryway_central.db.models_alerts import Alert, AlertDelivery
from ferryway_central.notify import catalog as notify_catalog
from ferryway_central.notify import ping
from ferryway_central.notify import service as notify_service
from ferryway_central.notify.backup_hooks import AlertBackupHooks
from ferryway_central.notify.events import EventId
from ferryway_central.notify.restore_hooks import AlertRestoreHooks
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.recovery import catalog_format
from tests import fake_tools
from tests import recovery_fixtures as rfx
from tests import secrets_fixtures as sx
from tests.agents import EnrolledNode, send, wait_until
from tests.destinations_fixtures import Env as DestEnv
from tests.destinations_fixtures import central, create_destination
from tests.fake_receiver import FakeReceiver, Reply, fake_receiver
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
    step_up,
)
from tests.leak_scan import (
    Canaries,
    Recorder,
    Scan,
    dump_tables,
    forms,
    log_texts,
    sqlite_files,
)
from tests.recovery_fixtures import needs_restic, registry_reset
from tests.restore_fixtures import FakeAgent, add_copy, default_answer, pump
from tests.stage6 import READS, agent_session, backup_result, call, runtime_of, serve_until_backup
from tests.test_backup import Env as BackupEnv
from tests.test_backup import accept, env, node, password, setup_node

__all__ = ["env", "node", "registry_reset"]  # pytest fixtures used here

# Invented secrets: long enough to scan without false hits, never used anywhere else.
SMB_PASSWORD = "fw-canary-smb-password-0001"  # noqa: S105 - fake test value
SMB_PASSWORD_2 = "fw-canary-smb-password-0002"  # noqa: S105 - fake test value
S3_KEY_ID = "GKcanaryexample000000001"
S3_SECRET = "fw-canary-s3-secret-access-key-0001"  # noqa: S105 - fake test value
SFTP_PASSWORD = "fw-canary-sftp-password-0001"  # noqa: S105 - fake test value
TELEGRAM_TOKEN = "123456789:fw-canary-telegram-token-0001"  # noqa: S105 - fake test value
HEADER_VALUE = "fw-canary-webhook-header-0001"
HMAC_SECRET = "fw-canary-webhook-hmac-secret-0001"  # noqa: S105 - fake test value
URL_PATH_TOKEN = "fw-canary-webhook-path-token-0001"  # noqa: S105 - fake test value
URL_QUERY_TOKEN = "fw-canary-webhook-query-token-0001"  # noqa: S105 - fake test value
URL_USER_PASSWORD = "fw-canary-webhook-userinfo-0001"  # noqa: S105 - fake test value
PING_OK_TOKEN = "fw-canary-ping-success-token-0001"  # noqa: S105 - fake test value
PING_KO_TOKEN = "fw-canary-ping-failure-token-0001"  # noqa: S105 - fake test value
PING_KO_PASSWORD = "fw-canary-ping-userinfo-0001"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


def closed_port() -> int:
    """A local port nothing listens on (a refused connection)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def collect_common(
    scan: Scan,
    client: TestClient,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    recorder: Recorder,
) -> None:
    """Responses, access log, logs, standard streams, every table, the SQLite files and the
    catalog export of the running central."""
    for path in ("/api/v1/audit?limit=500", "/api/v1/alerts?limit=200"):
        client.get(path)
    for fmt in ("csv", "json"):
        client.get("/api/v1/audit/export", params={"format": fmt})
    recorder.into(scan)
    scan.add_many("log", log_texts(caplog.records))
    out, err = capfd.readouterr()
    scan.add("stderr", "stdout", out)
    scan.add("stderr", "stderr", err)
    portal = client.portal
    assert portal is not None
    scan.add_many("db", portal.call(dump_tables, database_url))
    scan.add_many("db_file", sqlite_files(database_url))
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    catalog = portal.call(catalog_format.read_catalog, runtime.engine)
    scan.add("catalog", "export", catalog_format.encode(catalog))
    # Alert texts as every channel would render them, in every language.
    with session_of(client) as db:
        alerts = db(select(Alert))
    for alert in alerts:
        for language in notify_catalog.languages():
            for resolved in (False, True):
                message = notify_service.build_message(
                    alert,
                    language=language,
                    resolved=resolved,
                    web_url="https://ferryway.example.test",
                    zone=ZoneInfo("UTC"),
                )
                where = f"{alert.event} {language} {resolved}"
                scan.add("alert_text", where, f"{message.title}\n{message.text}")


# --- the scanner itself ------------------------------------------------------------------------


def test_scanner_finds_every_form_and_never_prints_a_value() -> None:
    import base64
    import json
    from urllib.parse import quote

    value = "fw-canary-scanner-self-test-0001"
    canaries = Canaries()
    canaries.add("probe", value)
    with pytest.raises(ValueError, match="shorter"):
        canaries.add("probe", "short-value")
    planted = {
        "raw": f"x {value} y",
        "json": json.dumps({"k": value + '"\n'}),
        "url": "q=" + quote(value + " /", safe=""),
        "hex": value.encode().hex(),
        "b64-0": base64.b64encode(value.encode()).decode(),
        "b64-1": base64.b64encode(b"A" + value.encode()).decode(),
        "b64-2": base64.urlsafe_b64encode(b"AB" + value.encode() + b"\xff\xfe").decode(),
        "basic-auth": base64.b64encode(f"user:{value}".encode()).decode(),
    }
    scan = Scan(canaries)
    for name, text in planted.items():
        scan.add("probe", name, text)
    scan.add("probe", "bytes", b"\x00" + value.encode() + b"\x00")
    scan.add("probe", "clean", "nothing here " + value[:-1])
    hits = scan.hits()
    assert sorted(h.location for h in hits) == sorted([*planted, "bytes"])
    message = ""
    try:
        scan.assert_clean()
    except AssertionError as err:
        message = str(err)
    assert "probe in probe at raw" in message and value not in message
    assert scan.hits(lambda kind, collector, location: True) == []
    assert all(len(text) >= 8 for _, text in forms(value))


# --- destinations ------------------------------------------------------------------------------


def smb(password: str, name: str = "smb-example") -> dict[str, Any]:
    return {
        "name": name,
        "kind": "smb",
        "params": {"host": "nas.example.test", "user": "backup", "share": "backup"},
        "secrets": {"password": password},
    }


@pytest.fixture
def dest_env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[DestEnv]:
    caplog.set_level(logging.DEBUG)
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


def test_destination_secrets(
    dest_env: DestEnv,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    env = dest_env
    client = env.client
    canaries = Canaries()
    canaries.add("destination_password", SMB_PASSWORD, SMB_PASSWORD_2, SFTP_PASSWORD)
    canaries.add("destination_password", fake_tools.WRONG_PASSWORD)
    canaries.add("s3_access_key_id", S3_KEY_ID)
    canaries.add("s3_secret_access_key", S3_SECRET)
    canaries.add("admin_password", ADMIN_PASSWORD)
    rec = Recorder()
    rec.attach(client)

    def up() -> dict[str, str]:
        return step_up(env.c, env.admin.secret)

    # Failures first: a wrong password (rclone repeats it in its error line), invalid forms
    # that also carry a secret, an unknown secret field.
    assert env.log is not None
    form = {k: v for k, v in smb(fake_tools.WRONG_PASSWORD).items() if k != "name"}
    r = client.post("/api/v1/destinations/test", json=form)
    assert (r.status_code, r.json()["ok"]) == (200, False), r.status_code
    calls = len(env.log.read_text().splitlines())
    assert calls > 0, "rclone did not run with the wrong password"
    r = client.post(
        "/api/v1/destinations", json=smb(fake_tools.WRONG_PASSWORD, "smb-bad"), headers=up()
    )
    assert (r.status_code, r.json().get("code")) == (422, "test_failed"), r.status_code
    assert len(env.log.read_text().splitlines()) > calls, "rclone did not run again"
    bad = smb(SMB_PASSWORD) | {"kind": "nfs-not-a-kind"}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = smb(SMB_PASSWORD) | {"secrets": {"password": SMB_PASSWORD, "token": SMB_PASSWORD_2}}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = smb(SMB_PASSWORD) | {"name": "x" * 500}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = {**smb(SMB_PASSWORD), "params": {"host": "nas.example.test", "user": "backup"}}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422

    # Good ones: SMB, S3 and SFTP, then a secret replaced.
    first = create_destination(env, smb(SMB_PASSWORD))
    s3 = {
        "name": "s3-example",
        "kind": "s3",
        "params": {"provider": "Other", "endpoint": "http://198.51.100.7:3900", "bucket": "b-a"},
        "secrets": {"access_key_id": S3_KEY_ID, "secret_access_key": S3_SECRET},
    }
    second = create_destination(env, s3)
    sftp = {
        "name": "sftp-example",
        "kind": "sftp",
        "params": {"host": "192.0.2.30", "user": "backup", "host_keys": fake_tools.HOST_KEY},
        "secrets": {"password": SFTP_PASSWORD},
    }
    create_destination(env, sftp)
    url = f"/api/v1/destinations/{first['id']}"
    r = client.patch(url, json={"secrets": {"password": SMB_PASSWORD_2}}, headers=up())
    assert r.status_code == 200, r.status_code
    for d in client.get("/api/v1/destinations").json():
        client.get(f"/api/v1/destinations/{d['id']}")
        client.post(f"/api/v1/destinations/{d['id']}/test")
    r = client.request(
        "DELETE",
        f"/api/v1/destinations/{second['id']}",
        json={"name": "s3-example"},
        headers=up(),
    )
    assert r.status_code == 200, r.status_code

    # The secrets reached rclone, through its environment only.
    assert env.log is not None
    tool_log = env.log.read_text()
    assert "RCLONE_CONFIG_DEST_PASS" in tool_log
    assert "RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY" in tool_log

    scan = Scan(canaries)
    scan.add("tool_log", "argv", tool_log)
    collect_common(scan, client, database_url, caplog, capfd, rec)
    assert {"responses", "log", "db", "catalog"} <= scan.collectors()
    assert len(rec.responses) > 15
    scan.assert_clean()


# --- notification channels and alerts -----------------------------------------------------------


@pytest.fixture
def app_env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, Admin]]:
    caplog.set_level(logging.DEBUG)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield client, admin


def _commit(client: TestClient, fn: Any) -> Any:
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    assert client.portal is not None

    async def run() -> Any:
        async with runtime.session_factory() as db:
            result = await fn(db)
            await db.commit()
            return result

    return client.portal.call(run)


def _receiver_texts(rx: FakeReceiver) -> list[tuple[str, str]]:
    out = []
    for i, req in enumerate(rx.requests):
        head = "\n".join(f"{k}: {v}" for k, v in req.headers.items())
        text = f"{req.method} {req.path}\n{head}\n{req.body.decode('latin-1')}"
        out.append((f"{i} {req.method} {req.path.split('?')[0][:12]}", text))
    return out


def test_channel_and_alert_secrets(
    app_env: tuple[TestClient, Admin],
    c: Clock,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    client, _admin = app_env
    canaries = Canaries()
    canaries.add("telegram_token", TELEGRAM_TOKEN)
    canaries.add("webhook_header", HEADER_VALUE)
    canaries.add("hmac_secret", HMAC_SECRET)
    canaries.add("webhook_url_token", URL_PATH_TOKEN, URL_QUERY_TOKEN, URL_USER_PASSWORD)
    rec = Recorder()
    rec.attach(client)
    with fake_receiver(telegram_token=TELEGRAM_TOKEN) as rx:
        host = rx.url.removeprefix("http://")
        webhook_url = (
            f"http://hook-user:{URL_USER_PASSWORD}@{host}/hook/{URL_PATH_TOKEN}"
            f"?apikey={URL_QUERY_TOKEN}"
        )
        telegram = {
            "kind": "telegram",
            "name": "telegram-example",
            "language": "en",
            "telegram": {"token": TELEGRAM_TOKEN, "chat_id": "-100123", "api_url": rx.url},
        }
        webhook = {
            "kind": "webhook",
            "name": "gateway-example",
            "language": "it",
            "webhook": {
                "url": webhook_url,
                "headers": [{"name": "X-Api-Key", "value": HEADER_VALUE}],
                "hmac_secret": HMAC_SECRET,
            },
        }
        # Invalid bodies that also carry secrets.
        bad = {**telegram, "telegram": {**telegram["telegram"], "chat_id": "not a chat"}}
        assert client.post("/api/v1/alerts/channels", json=bad).status_code in (400, 422)
        bad = {**webhook, "min_severity": "loud"}
        assert client.post("/api/v1/alerts/channels", json=bad).status_code == 422
        bad = {**webhook, "webhook": {**webhook["webhook"], "url": webhook_url + "#frag"}}
        assert client.post("/api/v1/alerts/channels", json=bad).status_code in (400, 422)
        bad = {**webhook, "webhook": {**webhook["webhook"], "hmac_secret": "short-hmac"}}
        assert client.post("/api/v1/alerts/channels", json=bad).status_code in (400, 422)

        tg = client.post("/api/v1/alerts/channels", json=telegram)
        wh = client.post("/api/v1/alerts/channels", json=webhook)
        assert (tg.status_code, wh.status_code) == (201, 201)
        unreachable = {
            **webhook,
            "name": "unreachable-example",
            "webhook": {
                **webhook["webhook"],
                "url": f"http://127.0.0.1:{closed_port()}/hook/{URL_PATH_TOKEN}",
            },
        }
        down = client.post("/api/v1/alerts/channels", json=unreachable)
        assert down.status_code == 201, down.status_code
        for ch in (tg, wh, down):
            r = client.post(f"/api/v1/alerts/channels/{ch.json()['id']}/test")
            assert r.status_code == 200, r.status_code
        # Receivers that fail and echo what they got: a refused bot token, a server error.
        echo = f"bad token {TELEGRAM_TOKEN} for {URL_PATH_TOKEN}".encode()
        rx.reply(Reply(401, echo), Reply(500, echo), Reply(502, echo))
        for ch in (tg, wh):
            r = client.post(f"/api/v1/alerts/channels/{ch.json()['id']}/test")
            assert r.status_code == 200, r.status_code
        r = client.patch(
            f"/api/v1/alerts/channels/{wh.json()['id']}",
            json={"name": "gateway-renamed", "min_severity": "low"},
        )
        assert r.status_code == 200, r.status_code
        _commit(
            client,
            lambda db: notify_service.raise_alert(
                db, EventId.NODE_UNREACHABLE, "node:1", {"node": "node-example"}
            ),
        )
        notifier = client.app.state.notifier  # type: ignore[attr-defined]
        assert client.portal is not None
        rx.reply(Reply(500, echo))
        client.portal.call(notifier.deliver_due, c.now)
        c.advance(minutes=10)
        client.portal.call(notifier.deliver_due, c.now)
        client.get("/api/v1/alerts/channels")
        for item in client.get("/api/v1/alerts").json()["items"]:
            client.get(f"/api/v1/alerts/{item['id']}")
        received = _receiver_texts(rx)

    # Every secret reached its receiver.
    paths = [r.path for r in rx.requests]
    assert any(p == f"/bot{TELEGRAM_TOKEN}/sendMessage" for p in paths)
    hooks = [r for r in rx.requests if r.path.startswith(f"/hook/{URL_PATH_TOKEN}?apikey=")]
    assert hooks and all(r.headers.get("X-Api-Key") == HEADER_VALUE for r in hooks)
    assert all(r.headers.get("Authorization", "").startswith("Basic ") for r in hooks)
    with session_of(client) as db:
        errors = [d.last_error for d in db(select(AlertDelivery))]
    assert any(errors), "no delivery failed"

    scan = Scan(canaries)
    scan.add_many("receiver", received)
    collect_common(scan, client, database_url, caplog, capfd, rec)

    def allowed(kind: str, collector: str, location: str) -> bool:
        if collector != "receiver":
            return False
        if kind == "telegram_token":
            return location.split(" ")[2].startswith("/bot")
        if kind in ("webhook_header", "webhook_url_token"):
            return location.split(" ")[2].startswith("/hook/")
        return False  # the HMAC secret signs; it is never sent

    scan.assert_clean(allowed)


# --- a round with heartbeat pings, backups and restores -----------------------------------------


def _wait_run(client: TestClient, run_id: str, timeout: float = 30.0) -> dict[str, Any]:
    run: dict[str, Any] = {}

    def finished() -> bool:
        nonlocal run
        run = client.get(f"/api/v1/schedule-runs/{run_id}").json()
        return bool(run["status"] != "running" and run["ping_status"] not in ("pending",))

    wait_until(finished, timeout)
    return run


def test_round_backup_restore_secrets(
    env: BackupEnv,
    node: EnrolledNode,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    client = env.client
    runtime = runtime_of(client)
    # The real alert hooks (the fixture records them instead), so alert rows and texts exist.
    runtime.backup_alerts = AlertBackupHooks(runtime.session_factory)
    runtime.restore_alerts = AlertRestoreHooks(runtime.session_factory)
    # The real ping sender without its retry waits.
    runtime.round_ping = functools.partial(ping.round_ping, waits=(timedelta(0),) * 2)
    canaries = Canaries()
    canaries.add("ping_url_token", PING_OK_TOKEN, PING_KO_TOKEN, PING_KO_PASSWORD)
    canaries.add("definition_value", *sx.ALL)
    canaries.add("repository_password", password(env))
    canaries.add("master_key", env.admin.master_key, env.admin.master_key.replace("-", ""))
    canaries.add("totp_secret", env.admin.secret)
    canaries.add("admin_password", ADMIN_PASSWORD)
    rec = Recorder()
    rec.attach(client)
    with fake_receiver() as rx, agent_session(env.agent, node) as (ws, _welcome):
        setup_node(env, ws)
        stack_id = env.stacks["compose:example"]["id"]
        # The definitions the agent sent carry the definition canaries (all but the Portainer
        # ones), and central kept them.
        sent = b"".join(result.SerializeToString() for result in READS.values())
        portainer_only = {sx.PORTAINER_ENV_SECRET, sx.PEM_SECRET}
        absent = [
            i for i, v in enumerate(sx.ALL) if v not in portainer_only and v.encode() not in sent
        ]
        assert absent == [], f"definition canaries not sent (positions in sx.ALL): {absent}"
        for stack in env.stacks.values():
            versions = client.get(f"/api/v1/stacks/{stack['id']}/definitions").json()
            assert versions, stack["key"]
            for v in versions:
                client.get(f"/api/v1/stacks/{stack['id']}/definitions/{v['version']}")
        host = rx.url.removeprefix("http://")
        ok_url = f"{rx.url}/api/push/{PING_OK_TOKEN}?status=up&msg=OK"
        ko_url = f"http://monitor:{PING_KO_PASSWORD}@{host}/api/push/{PING_KO_TOKEN}?status=down"
        base = {"name": "nightly-example", "time": "02:30", "weekdays": [0, 1, 2]}
        bad = {**base, "stack_ids": [stack_id], "ping_success_url": ok_url + "#frag"}
        assert client.post("/api/v1/schedules", json=bad).status_code == 422
        bad = {**base, "stack_ids": [stack_id], "ping_failure_url": ko_url, "time": "25:00"}
        assert client.post("/api/v1/schedules", json=bad).status_code == 422
        body = {**base, "stack_ids": [stack_id], "ping_success_url": ok_url}
        body["ping_failure_url"] = ko_url
        r = client.post("/api/v1/schedules", json=body)
        assert r.status_code == 201, r.status_code
        sid = r.json()["id"]
        client.patch(f"/api/v1/schedules/{sid}", json={"name": "renamed-example"})

        # Round 1: the backup fails (the repository refuses the password); the failure URL
        # is called and the monitor answers with errors that repeat the address it got.
        echo = f"no monitor for {ko_url}".encode()
        rx.reply(*(Reply(500, echo) for _ in range(3)))
        run_id = client.post(f"/api/v1/schedules/{sid}/run").json()["run_id"]
        op = serve_until_backup(ws, timeout=15.0)
        assert op.backup.repository_password == password(env)  # the agent got it
        accept(ws, op)
        failed = backup_result(
            op.operation_id,
            outcome=pb.OPERATION_OUTCOME_FAILED,
            failure=pb.BACKUP_FAILURE_PREFLIGHT_PASSWORD,
            snapshot="",
            touched=False,
        )
        send(ws, pb.Frame(operation_result=failed))
        run = _wait_run(client, run_id)
        assert (run["status"], run["ping_status"]) == ("failed", "failed"), run["status"]

        # Round 2: the backup succeeds, the success URL is called.
        run_id = client.post(f"/api/v1/schedules/{sid}/run").json()["run_id"]
        op = serve_until_backup(ws, timeout=15.0)
        accept(ws, op)
        send(ws, pb.Frame(operation_result=backup_result(op.operation_id, snapshot="4" * 64)))
        run = _wait_run(client, run_id)
        assert (run["status"], run["ping_status"]) == ("succeeded", "sent"), run["status"]
        for path in ("/schedules", f"/schedules/{sid}", f"/schedules/{sid}/runs"):
            client.get(f"/api/v1{path}")
        client.get("/api/v1/schedule-runs")
        client.get(f"/api/v1/operations/{op.operation_id}")
        client.get(f"/api/v1/operations/{op.operation_id}/logs")

        # A restore in place whose data step fails (the stack is started again), then a
        # restore to new volumes that succeeds.
        copy_id = add_copy(client)

        def data_fails(o: pb.Operation) -> pb.OperationResult | None:
            if o.type == "restore.data":
                return pb.OperationResult(
                    outcome=pb.OPERATION_OUTCOME_FAILED,
                    detail="restic",
                    restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
                )
            return default_answer(o)

        agent = FakeAgent(ws, answers={"restore.data": data_fails})

        def restore_state(rid: str) -> dict[str, Any]:
            body: dict[str, Any] = client.get(f"/api/v1/restores/{rid}").json()
            return body

        r = client.post(
            "/api/v1/restores",
            json={"stack_id": stack_id, "copy_id": str(copy_id), "mode": "in_place"},
        )
        assert r.status_code == 201, r.status_code
        rid = str(r.json()["restore_id"])
        pump([agent], lambda: restore_state(rid)["state"] == "ready")
        r = client.post(
            f"/api/v1/restores/{rid}/start",
            json={"name": "example", "skip_safety_copy": True},
            headers=step_up(env.c, env.admin.secret),
        )
        assert r.status_code == 202, r.status_code
        pump([agent], lambda: restore_state(rid)["run_state"] in ("succeeded", "failed"))
        assert restore_state(rid)["run_state"] == "failed"
        agent.answers.clear()
        r = client.post(
            "/api/v1/restores",
            json={
                "stack_id": stack_id,
                "copy_id": str(copy_id),
                "mode": "new_volumes",
                "target_node_id": node.node_id,
            },
        )
        assert r.status_code == 201, r.status_code
        rid2 = str(r.json()["restore_id"])
        pump([agent], lambda: restore_state(rid2)["state"] == "ready")
        assert client.post(f"/api/v1/restores/{rid2}/start", json={}).status_code == 202
        pump([agent], lambda: restore_state(rid2)["run_state"] in ("succeeded", "failed"))
        assert restore_state(rid2)["run_state"] == "succeeded"
        data = agent.of_type("restore.data")
        assert data and all(o.restore_data.repository.password == password(env) for o in data)
        client.get("/api/v1/restores")
        for restore_id in (rid, rid2):
            client.get(f"/api/v1/restores/{restore_id}")
        for item in client.get("/api/v1/alerts").json()["items"]:
            client.get(f"/api/v1/alerts/{item['id']}")
        assert runtime.restores is not None
        call(client, runtime.restores.close)
        received = _receiver_texts(rx)

    paths = [req.path for req in rx.requests]
    assert any(PING_KO_TOKEN in p for p in paths) and any(PING_OK_TOKEN in p for p in paths)
    with session_of(client) as db:
        alerts = db(select(Alert))
    assert alerts, "no alert raised"

    scan = Scan(canaries)
    scan.add_many("receiver", received)
    collect_common(scan, client, database_url, caplog, capfd, rec)

    def allowed(kind: str, collector: str, location: str) -> bool:
        return kind == "ping_url_token" and collector == "receiver"

    scan.assert_clean(allowed)


# --- catalog copy ------------------------------------------------------------------------------


@needs_restic
async def test_catalog_copy_secrets(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    database_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    registry_reset: None,
) -> None:
    """A written catalog copy, one to a repository made with another password and one to an
    invalid destination: the sealed values stay sealed inside the catalog, the catalog
    password and the master key appear nowhere."""
    from ferryway_central import audit, settings_store
    from ferryway_central.recovery import copier, locations
    from ferryway_central.recovery.restic import Restic

    caplog.set_level(logging.DEBUG)
    ks = rfx.keyset()
    canaries = Canaries()
    canaries.add("catalog_password", ks.catalog_password())
    canaries.add("master_key", rfx.MASTER.hex(), base64.urlsafe_b64encode(rfx.MASTER).decode())
    canaries.add("totp_secret", rfx.TOTP_SECRET.decode())
    canaries.add("portainer_api_key", rfx.API_KEY.decode())
    await rfx.populate(session_factory, ks)
    good, wrong = tmp_path / "good", tmp_path / "wrong"
    good.mkdir()
    wrong.mkdir()
    wrong_access = rfx.local_access(wrong, destination_id="dest-wrong")
    await Restic(
        locations.catalog_location(wrong_access), "fw-canary-other-password-01", binary=rfx.RESTIC
    ).init()
    bad = locations.DestinationAccess(
        kind="local", params={"path": "relative/path"}, destination_id="dest-bad", label="bad"
    )
    rfx.provide_destinations(rfx.local_access(good, destination_id="dest-good"), wrong_access, bad)

    class Runtime:
        engine = migrated
        keys = ks
        setup_completed = True

    Runtime.session_factory = session_factory  # type: ignore[attr-defined]
    cp = copier.CatalogCopier(Runtime(), restic_binary=rfx.RESTIC)  # type: ignore[arg-type]
    try:
        results = {r.key: (r.ok, r.code) for r in await cp.copy_now("test")}
    finally:
        await cp.close()
    assert results["dest-good"] == (True, None), results
    assert results["dest-wrong"] == (False, "master_key_wrong"), results
    assert results["dest-bad"][0] is False, results
    # The copy holds the sealed values, still sealed: read back with the catalog password.
    restic = Restic(
        locations.catalog_location(rfx.local_access(good)), ks.catalog_password(), binary=rfx.RESTIC
    )
    (snapshot,) = await restic.snapshots(copier.TAG)
    copied = await restic.dump(snapshot.id, "/" + catalog_format.FILENAME)
    assert b"totp_credentials" in copied

    scan = Scan(canaries)
    scan.add("catalog", "written copy", copied)
    for path in sorted(tmp_path.rglob("*")):
        if path.is_file():
            scan.add("destination_files", str(path.relative_to(tmp_path)), path.read_bytes())
    async with session_factory() as s:
        entries, _ = await audit.query(s, audit.AuditFilter(), limit=500)
        state = await settings_store.get(s, copier.CATALOG_STATE)
        alerts = list(await s.scalars(select(Alert)))
    assert any(e.action == "catalog.copy" and e.outcome == "failure" for e in entries)
    assert alerts, "no alert raised"
    scan.add("audit", "entries", repr([(e.action, e.target, e.detail) for e in entries]))
    scan.add("settings", "catalog.state", repr(state))
    scan.add("alerts", "rows", repr([(a.event, a.key, a.params) for a in alerts]))
    scan.add_many("log", log_texts(caplog.records))
    out, err = capfd.readouterr()
    scan.add("stderr", "stdout", out)
    scan.add("stderr", "stderr", err)
    scan.add_many("db", await dump_tables(database_url))
    scan.add_many("db_file", sqlite_files(database_url))
    scan.assert_clean()
