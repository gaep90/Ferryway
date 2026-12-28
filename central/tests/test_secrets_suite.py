"""Secrets suite (P17): representative flows run with invented secret values (canaries), then
every place a secret could surface is scanned with :mod:`tests.leak_scan`: API answers
(status, headers, body) and access-log request lines, log records formatted with their
tracebacks, the process's standard streams, audit rows and exports, alert and delivery rows,
operation, restore and round rows, every database column and the raw SQLite file, the
catalog export, the fake tools' argument log and what external receivers got.

A canary may appear only where its purpose puts it (the stage 12 design's table): a
channel's token in the request line that channel sends, a header value in its own header, a
ping token in the request line of its own ping, a TOTP secret or recovery codes in the one
answer that shows them, the session token in ``Set-Cookie``, revealed definition values in the
``reveal`` answer. Each flow also checks that every canary reached its consumer, so a clean
scan is never the result of a flow that did nothing.

Setup, login and enrolment run inside :func:`test_setup_login_enrolment_secrets` with the
recorder attached from the first request; the other flows also scan the log records of their
fixtures' setup phase. Two flows end with a crawl of every GET route of the OpenAPI document,
as admin and as observer.
"""

import base64
import functools
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx2 as httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.agent_api import HEADER_PROXY_AUTH
from ferryway_central.auth.sessions import COOKIE_NAME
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
from ferryway_central.security.keys import parse_master_key
from tests import fake_tools
from tests import recovery_fixtures as rfx
from tests import secrets_fixtures as sx
from tests.agents import (
    EnrolledNode,
    agent_client,
    create_enrollment,
    enroll,
    new_csr,
    send,
    wait_until,
)
from tests.destinations_fixtures import Env as DestEnv
from tests.destinations_fixtures import central, create_destination
from tests.fake_receiver import Received, Reply, fake_receiver
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    session_of,
    step_up,
)
from tests.leak_scan import (
    Allowed,
    Canaries,
    Recorder,
    Scan,
    dump_tables,
    files_under,
    forms,
    log_texts,
    sqlite_files,
)
from tests.ports import free_port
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
OBSERVER = "observer-example"
OBSERVER_PASSWORD = "fw-canary-observer-password-0001"  # noqa: S105 - fake test value
NEW_ADMIN_PASSWORD = "fw-canary-admin-new-password-0001"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


def ok(response: httpx.Response, *codes: int) -> httpx.Response:
    """``response`` after checking its status (200 by default): a refused collector request
    would silently shrink what the scan covers."""
    expected = codes or (200,)
    assert response.status_code in expected, (response.request.url.path, response.status_code)
    return response


def collect_common(
    scan: Scan,
    client: TestClient,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    recorder: Recorder,
) -> None:
    """Responses, access log, logs (the fixtures' setup phase included), standard streams,
    every table, the SQLite files and the pre-migration copies, and the catalog export of the
    running central."""
    for path in ("/api/v1/audit?limit=500", "/api/v1/alerts?limit=200"):
        ok(client.get(path))
    for fmt in ("csv", "json"):
        ok(client.get("/api/v1/audit/export", params={"format": fmt}))
    recorder.into(scan)
    records = [*caplog.get_records("setup"), *caplog.records]
    scan.add_many("log", log_texts(records))
    out, err = capfd.readouterr()
    scan.add("stderr", "stdout", out)
    scan.add("stderr", "stderr", err)
    portal = client.portal
    assert portal is not None
    scan.add_many("db", portal.call(dump_tables, database_url))
    scan.add_many("db_file", sqlite_files(database_url))
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    scan.add_many("db_copies", files_under(runtime.settings.backup_dir))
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


def any_of(*rules: Allowed) -> Allowed:
    def allowed(kind: str, collector: str, location: str) -> bool:
        return any(rule(kind, collector, location) for rule in rules)

    return allowed


def rule(kind: str, collector: str, pattern: str) -> Allowed:
    """Allows ``kind`` in ``collector`` at locations matching ``pattern`` exactly."""
    compiled = re.compile(pattern)

    def allowed(k: str, c: str, location: str) -> bool:
        return k == kind and c == collector and compiled.fullmatch(location) is not None

    return allowed


# The stage 12 design's allowed appearances of account secrets (API answers only). The admin
# enrols in the setup wizard; the observer at its first login, in its own browser (answers
# located "observer ...").
ACCOUNT_RULES = any_of(
    rule("totp_secret", "responses", r"POST /api/v1/setup/admin body"),
    rule("recovery_code", "responses", r"POST /api/v1/setup/admin/totp body"),
    rule("observer_totp_secret", "responses", r"observer POST /api/v1/auth/login body"),
    rule("observer_recovery_code", "responses", r"observer POST /api/v1/auth/mfa body"),
    rule(
        "observer_session_token", "responses", r"observer POST /api/v1/auth/mfa header set-cookie"
    ),
    rule("master_key", "responses", r"POST /api/v1/setup/master-key body"),
    rule("session_token", "responses", r"POST /api/v1/auth/mfa header set-cookie"),
    rule("enrolment_token", "responses", r"POST /api/v1/nodes/enrollment body"),
)


def add_recovery_codes(canaries: Canaries, codes: list[str], kind: str = "recovery_code") -> None:
    for code in codes:
        canaries.add(kind, code, code.replace("-", ""))


def add_admin(canaries: Canaries, client: TestClient, admin: Admin) -> None:
    """The admin's password, TOTP secret, recovery codes, master key (text and bytes) and
    session token."""
    canaries.add("admin_password", ADMIN_PASSWORD)
    canaries.add("totp_secret", admin.secret)
    add_recovery_codes(canaries, admin.recovery_codes)
    canaries.add("master_key", admin.master_key, admin.master_key.replace("-", ""))
    canaries.add_binary("master_key", parse_master_key(admin.master_key))
    session = client.cookies.get(COOKIE_NAME)
    assert session, "no session cookie"
    canaries.add("session_token", session)


@contextmanager
def observer(
    client: TestClient, c: Clock, admin: Admin, rec: Recorder, canaries: Canaries
) -> Iterator[TestClient]:
    """A signed-in observer (created by the admin, enrolled in its own browser) whose
    password, TOTP secret, recovery codes and session token are canaries."""
    body = {"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"}
    ok(client.post("/api/v1/users", json=body, headers=step_up(c, admin.secret)), 201)
    canaries.add("user_password", OBSERVER_PASSWORD)
    with other_client(client, headers=dict(CSRF)) as obs:
        rec.attach(obs, "observer")
        secret, codes = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        canaries.add("observer_totp_secret", secret)
        add_recovery_codes(canaries, codes, "observer_recovery_code")
        session = obs.cookies.get(COOKIE_NAME)
        assert session, "no observer session cookie"
        canaries.add("observer_session_token", session)
        yield obs


_PARAM = re.compile(r"\{(\w+)(?::\w+)?\}")


def _harvest(body: Any, found: dict[str, list[str]]) -> None:
    """Ids in an answer, by field name (``id``, ``*_id``, ``version``)."""
    if isinstance(body, list):
        for item in body:
            _harvest(item, found)
    elif isinstance(body, dict):
        for key, value in body.items():
            if isinstance(value, dict | list):
                _harvest(value, found)
            elif (
                isinstance(value, str | int)
                and not isinstance(value, bool)
                and (key in ("id", "version") or key.endswith("_id"))
                and str(value) not in found[key]
            ):
                found[key].append(str(value))


# Required query parameters of GET routes; ``{name}`` takes an id the crawl has seen.
CRAWL_QUERY = {
    "/api/v1/migrations/targets": {"stack_id": "{stack_id}"},
    "/api/v1/restores/targets": {"stack_id": "{stack_id}", "mode": "new_volumes"},
    "/api/v1/schedules/preview": {"time": "02:30", "weekdays": "1"},
    "/api/v1/stacks/{stack_id}/definitions/{version}/diff": {"against": "{version}"},
}


def crawl(
    client: TestClient,
) -> tuple[dict[str, tuple[str, dict[str, str]]], dict[str, int]]:
    """GET every route of the OpenAPI document. Path parameters are filled from the ids the
    list route above them returned (``/stacks`` for ``/stacks/{stack_id}``), then from any
    answer with a field of the parameter's name; required query parameters from
    :data:`CRAWL_QUERY` (an id placeholder takes the path's own value first). Returns the URL
    and query used and the status of each route; a route whose ids no answer gave is not
    reached (status 0)."""
    schema = client.app.openapi()  # type: ignore[attr-defined]
    routes = sorted(p for p, ops in schema["paths"].items() if "get" in ops)
    by_route: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    anywhere: dict[str, list[str]] = defaultdict(list)
    urls: dict[str, tuple[str, dict[str, str]]] = {}
    statuses: dict[str, int] = {}
    for _ in range(4):  # nested routes need the ids of the routes above them
        progressed = False
        for route in routes:
            if route in urls:
                continue
            url, chosen = route, {}
            for param in _PARAM.findall(route):
                parent = route.split("/{" + param)[0]
                above = by_route.get(parent, {})
                candidates = above.get(param) or above.get("id") or anywhere.get(param)
                if not candidates:
                    break
                chosen[param] = candidates[0]
                url = _PARAM.sub(candidates[0], url, count=1)
            else:
                query = {}
                for key, value in CRAWL_QUERY.get(route, {}).items():
                    if value.startswith("{"):
                        name = value[1:-1]
                        listed = by_route.get(f"/api/v1/{name.removesuffix('_id')}s", {})
                        seen = [chosen[name]] if name in chosen else []
                        seen = seen or anywhere.get(name) or listed.get("id") or []
                        if not seen:
                            continue
                        value = seen[0]
                    query[key] = value
                r = client.get(url, params=query)
                urls[route], statuses[route] = (url, query), r.status_code
                progressed = True
                if r.headers.get("content-type", "").startswith("application/json"):
                    _harvest(r.json(), by_route[route])
                    _harvest(r.json(), anywhere)
        if not progressed:
            break
    unreached = set(routes) - set(urls)
    assert [route for route, status in statuses.items() if status >= 500] == []
    return urls, {**statuses, **dict.fromkeys(unreached, 0)}


def crawl_both(client: TestClient, obs: TestClient, *, unreached: set[str]) -> None:
    """The crawl as admin, then the same URLs as observer. ``unreached``: the routes the flow
    has no ids for (asserted, so a new route is never skipped unnoticed)."""
    urls, statuses = crawl(client)
    assert {route for route, status in statuses.items() if status == 0} == unreached
    reached = [route for route, status in statuses.items() if status]
    assert sum(statuses[route] == 200 for route in reached) >= len(reached) * 2 // 3, statuses
    for route, (url, query) in urls.items():
        assert obs.get(url, params=query).status_code < 500, route


def closed_port() -> int:
    """A local port nothing listens on (a refused connection)."""
    return free_port()


def received_parts(
    requests: list[Received], label: Callable[[Received], str]
) -> list[tuple[str, str]]:
    """What a fake receiver got, split into request line, each header and body, located by
    a label the test gives each request (never its path, which holds secrets)."""
    out = []
    for i, req in enumerate(requests):
        where = f"{i} {label(req)}"
        out.append((f"{where} line", f"{req.method} {req.path} HTTP/1.1"))
        for name, value in req.headers.items():
            out.append((f"{where} header {name.lower()}", f"{name}: {value}"))
        out.append((f"{where} body", req.body.decode("latin-1")))
    return out


# --- the scanner itself ------------------------------------------------------------------------


def test_scanner_finds_every_form_and_never_prints_a_value() -> None:
    import json
    from urllib.parse import quote

    from ferryway_central.destinations.obscure import obscure
    from ferryway_central.security.keys import encode_grouped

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
    # rclone's obscuring is reversible (random IV): found by revealing every base64url run.
    scan.add("probe", "obscured", f'pass = "{obscure(value)}" (x)')
    scan.add("probe", "obscured-tail", f"obscured {obscure(value)}z.")
    scan.add("probe", "clean", "nothing here " + value[:-1] + " " + obscure(value[:-1]))
    # A binary key: as bytes, hex, base32 grouped and not, base64 inside a longer blob.
    key = bytes(range(100, 132))
    canaries.add_binary("binary", key)
    binary = {
        "bin-bytes": b"\x01" + key,
        "bin-hex": key.hex().upper(),
        "bin-b32": base64.b32encode(key).decode().rstrip("=").lower(),
        "bin-grouped": encode_grouped(key),
        "bin-b64": base64.b64encode(b"\x00\x01" + key + b"\x02").decode(),
    }
    for name, blob in binary.items():
        scan.add("probe", name, blob)
    with pytest.raises(ValueError, match="shorter"):
        canaries.add_binary("binary", b"\x00" * 11)
    hits = scan.hits()
    expected = [*planted, "bytes", "obscured", "obscured-tail", *binary]
    assert sorted(h.location for h in hits) == sorted(expected)
    assert {h.form for h in hits if h.location.startswith("obscured")} == {"obscured:raw"}
    message = ""
    try:
        scan.assert_clean()
    except AssertionError as err:
        message = str(err)
    assert "probe in probe at raw" in message and value not in message
    assert scan.hits(lambda kind, collector, location: True) == []
    assert all(len(text) >= 8 for _, text in forms(value))


# --- setup, login, enrolment and the GET crawl ---------------------------------------------------


# GET routes the setup flow has no ids for (nothing of that kind exists yet).
SETUP_UNREACHED = {
    "/api/v1/alerts/{alert_id}",
    "/api/v1/copies/{copy_id}/download",
    "/api/v1/copies/{copy_id}/files",
    "/api/v1/destinations/{destination_id}",
    "/api/v1/migrations/{migration_id}",
    "/api/v1/operations/{operation_id}",
    "/api/v1/operations/{operation_id}/logs",
    "/api/v1/portainer-instances/{instance_id}/backups",
    "/api/v1/portainer-instances/{instance_id}/environments",
    "/api/v1/repositories/{repository_id}/maintenance",
    "/api/v1/restores/{restore_id}",
    "/api/v1/schedule-runs/{run_id}",
    "/api/v1/schedules/{schedule_id}",
    "/api/v1/schedules/{schedule_id}/runs",
    "/api/v1/stacks/{stack_id}",
    "/api/v1/stacks/{stack_id}/claims",
    "/api/v1/stacks/{stack_id}/copies",
    "/api/v1/stacks/{stack_id}/definitions",
    "/api/v1/stacks/{stack_id}/definitions/{version}",
    "/api/v1/stacks/{stack_id}/definitions/{version}/diff",
    "/api/v1/stacks/{stack_id}/destination",
    "/api/v1/stacks/{stack_id}/downtime",
    "/api/v1/stacks/{stack_id}/estimate",
    "/api/v1/stacks/{stack_id}/restore-tests",
    "/api/v1/stacks/{stack_id}/second-destination",
    "/api/v1/stacks/{stack_id}/retention",
    "/api/v1/stacks/{stack_id}/schedules",
}


def test_setup_login_enrolment_secrets(
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
) -> None:
    """The setup wizard, logins, a password change, a node enrolment and an observer, with
    the recorder attached from the first request: each secret only in the one answer that
    shows it, the setup code only in its one log line."""
    caplog.set_level(logging.DEBUG)
    canaries = Canaries()
    rec = Recorder()
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        rec.attach(client)
        assert code is not None
        canaries.add("setup_code", code, code.replace("-", ""))
        # A wrong setup code first: the answer must not repeat either code.
        r = client.post(
            "/api/v1/setup/admin",
            json={"username": ADMIN_NAME, "password": ADMIN_PASSWORD},
            headers={"X-Setup-Code": "AAAA-BBBB-CCCC-DDDD"},
        )
        assert r.status_code in (401, 403), r.status_code
        ok(client.get("/api/v1/setup/status"))
        admin = complete_setup(client, code, c)
        # A wrong password, then the right one (normal login, not enrolment).
        r = client.post(
            "/api/v1/auth/login", json={"username": ADMIN_NAME, "password": NEW_ADMIN_PASSWORD}
        )
        assert r.status_code == 401, r.status_code
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        add_admin(canaries, client, admin)
        ok(client.get("/api/v1/auth/me"))
        # Password change: a wrong current password, then the right one; sign in again.
        canaries.add("admin_password", NEW_ADMIN_PASSWORD)
        r = client.post(
            "/api/v1/auth/me/password",
            json={"current": NEW_ADMIN_PASSWORD, "new": NEW_ADMIN_PASSWORD},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code in (400, 401, 403, 422), r.status_code
        r = client.post(
            "/api/v1/auth/me/password",
            json={"current": ADMIN_PASSWORD, "new": NEW_ADMIN_PASSWORD},
            headers=step_up(c, admin.secret),
        )
        ok(r, 204)
        ok(client.post("/api/v1/auth/logout"), 204)
        login(client, c, ADMIN_NAME, NEW_ADMIN_PASSWORD, admin.secret)
        session = client.cookies.get(COOKIE_NAME)
        assert session
        canaries.add("session_token", session)

        # A node enrolment: the token is shown once; a reused token is refused.
        enrolment = create_enrollment(client, c, admin, "node-example")
        canaries.add("enrolment_token", enrolment["token"])
        ok(client.get("/api/v1/nodes"))
        with agent_client(client) as agent:
            rec.attach(agent, "agent")
            canaries.add("proxy_secret", agent.headers[HEADER_PROXY_AUTH])
            key, csr = new_csr()
            canaries.add_binary(
                "node_private_key", key.private_numbers().private_value.to_bytes(32)
            )
            ok(enroll(agent, enrolment["token"], csr))
            reused = enroll(agent, enrolment["token"], new_csr()[1])
            assert 400 <= reused.status_code < 500, reused.status_code
        node_id = ok(client.get("/api/v1/nodes")).json()[0]["id"]
        ok(client.get(f"/api/v1/nodes/{node_id}"))

        with observer(client, c, admin, rec, canaries) as obs:
            ok(obs.get("/api/v1/auth/me"))
            crawl_both(client, obs, unreached=SETUP_UNREACHED)
        assert len(rec.responses) > 50

        scan = Scan(canaries)
        collect_common(scan, client, database_url, caplog, capfd, rec)

    # The setup code: in exactly one log record, at WARNING.
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if code in r.getMessage()]
    assert [level for level, _ in lines] == ["WARNING"], [level for level, _ in lines]
    setup_code_line = rule("setup_code", "log", r"record \d+ WARNING \(ferryway[\w.]*\)")
    scan.assert_clean(any_of(ACCOUNT_RULES, setup_code_line))


# --- destinations ------------------------------------------------------------------------------


def smb(password: str, name: str = "smb-example") -> dict[str, Any]:
    return {
        "name": name,
        "kind": "smb",
        "params": {"host": "nas.example.test", "user": "backup", "share": "backup"},
        "secrets": {"password": password},
    }


def sftp_key() -> tuple[str, list[str], bytes]:
    """An invented OpenSSH private key, the lines of its body and its raw 32-byte seed (the
    canaries: the text as written, the seed however the key is re-encoded)."""
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    seed = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    body = [line for line in pem.splitlines() if line and not line.startswith("-----")]
    return pem, [line for line in body if len(line) >= 12], seed


@pytest.fixture
def dest_env(
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
) -> Iterator[DestEnv]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


def test_destination_secrets(
    capfd: pytest.CaptureFixture[str],
    dest_env: DestEnv,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)  # after the fixture's INFO: rclone's forwarded lines too
    env = dest_env
    client = env.client
    canaries = Canaries()
    canaries.add("destination_password", SMB_PASSWORD, SMB_PASSWORD_2, SFTP_PASSWORD)
    canaries.add("destination_password", fake_tools.WRONG_PASSWORD)
    canaries.add("s3_access_key_id", S3_KEY_ID)
    canaries.add("s3_secret_access_key", S3_SECRET)
    pem, pem_lines, seed = sftp_key()
    canaries.add("sftp_private_key", *pem_lines)
    canaries.add_binary("sftp_private_key", seed)
    add_admin(canaries, client, env.admin)
    rec = Recorder()
    rec.attach(client)

    def up() -> dict[str, str]:
        return step_up(env.c, env.admin.secret)

    assert env.log is not None

    def tool_calls() -> list[str]:
        assert env.log is not None
        return env.log.read_text().splitlines()

    # Failures first: a wrong password (rclone repeats it in its error line, in clear and
    # obscured), invalid forms that also carry a secret, an unknown secret field.
    form = {k: v for k, v in smb(fake_tools.WRONG_PASSWORD).items() if k != "name"}
    r = client.post("/api/v1/destinations/test", json=form)
    assert (r.status_code, r.json()["ok"]) == (200, False), r.status_code
    calls = len(tool_calls())
    assert calls > 0, "rclone did not run with the wrong password"
    r = client.post(
        "/api/v1/destinations", json=smb(fake_tools.WRONG_PASSWORD, "smb-bad"), headers=up()
    )
    assert (r.status_code, r.json().get("code")) == (422, "test_failed"), r.status_code
    assert len(tool_calls()) > calls, "rclone did not run again"
    # SFTP with no pinned host key: the host key is fetched first with a temporary config
    # holding the obscured password; the wrong password fails there.
    sftp_bad = {
        "kind": "sftp",
        "params": {"host": "192.0.2.31", "user": "backup"},
        "secrets": {"password": fake_tools.WRONG_PASSWORD},
    }
    calls = len(tool_calls())
    r = client.post("/api/v1/destinations/test", json=sftp_bad)
    assert (r.status_code, r.json()["ok"]) == (200, False), r.status_code
    assert any("--sftp-pin-host-key" in line for line in tool_calls()[calls:])
    # The same with the host key pinned: the normal connection fails.
    pinned = {**sftp_bad, "params": {**sftp_bad["params"], "host_keys": fake_tools.HOST_KEY}}
    r = client.post("/api/v1/destinations", json={"name": "sftp-bad", **pinned}, headers=up())
    assert (r.status_code, r.json().get("code")) == (422, "test_failed"), r.status_code
    bad = smb(SMB_PASSWORD) | {"kind": "nfs-not-a-kind"}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = smb(SMB_PASSWORD) | {"secrets": {"password": SMB_PASSWORD, "token": SMB_PASSWORD_2}}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = smb(SMB_PASSWORD) | {"name": "x" * 500}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = {**smb(SMB_PASSWORD), "params": {"host": "nas.example.test", "user": "backup"}}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422
    bad = {**pinned, "name": "sftp-bad-key", "secrets": {"private_key": pem[:-40]}}
    assert client.post("/api/v1/destinations", json=bad, headers=up()).status_code == 422

    # Good ones: SMB, S3, SFTP with a password and with a key, then a secret replaced.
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
    keyed = {**sftp, "name": "sftp-key-example", "secrets": {"private_key": pem}}
    create_destination(env, keyed)
    url = f"/api/v1/destinations/{first['id']}"
    r = client.patch(url, json={"secrets": {"password": SMB_PASSWORD_2}}, headers=up())
    assert r.status_code == 200, r.status_code
    destinations = ok(client.get("/api/v1/destinations")).json()
    assert len(destinations) == 4
    for d in destinations:
        ok(client.get(f"/api/v1/destinations/{d['id']}"))
        ok(client.post(f"/api/v1/destinations/{d['id']}/test"))
    r = client.request(
        "DELETE",
        f"/api/v1/destinations/{second['id']}",
        json={"name": "s3-example"},
        headers=up(),
    )
    assert r.status_code == 200, r.status_code

    # The secrets reached rclone, through its environment only.
    tool_log = env.log.read_text()
    assert "RCLONE_CONFIG_DEST_PASS" in tool_log
    assert "RCLONE_CONFIG_DEST_SECRET_ACCESS_KEY" in tool_log
    assert "RCLONE_CONFIG_DEST_KEY_PEM" in tool_log

    scan = Scan(canaries)
    scan.add("tool_log", "argv", tool_log)
    collect_common(scan, client, database_url, caplog, capfd, rec)
    assert {"responses", "log", "db", "catalog"} <= scan.collectors()
    assert len(rec.responses) > 15
    assert caplog.handler.level == logging.getLogger().level == logging.DEBUG
    assert logging.getLogger("ferryway_central").getEffectiveLevel() == logging.DEBUG
    scan.assert_clean()


# --- notification channels and alerts -----------------------------------------------------------


@pytest.fixture
def app_env(
    capfd: pytest.CaptureFixture[str],
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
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


def channel_label(req: Received) -> str:
    if req.path.startswith(f"/bot{TELEGRAM_TOKEN}/"):
        return "telegram"
    if req.path.startswith(f"/hook/{URL_PATH_TOKEN}"):
        return "hook"
    return "other"


# Each channel secret in its own place of its own channel's requests; nothing in bodies; the
# HMAC secret signs and is never sent.
CHANNEL_RULES = any_of(
    rule("telegram_token", "receiver", r"\d+ telegram line"),
    rule("webhook_url_token", "receiver", r"\d+ hook line"),
    rule("webhook_userinfo", "receiver", r"\d+ hook header authorization"),
    rule("webhook_header", "receiver", r"\d+ hook header x-api-key"),
)


def test_channel_and_alert_secrets(
    capfd: pytest.CaptureFixture[str],
    app_env: tuple[TestClient, Admin],
    c: Clock,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, admin = app_env
    canaries = Canaries()
    canaries.add("telegram_token", TELEGRAM_TOKEN)
    canaries.add("webhook_header", HEADER_VALUE)
    canaries.add("hmac_secret", HMAC_SECRET)
    canaries.add("webhook_url_token", URL_PATH_TOKEN, URL_QUERY_TOKEN)
    canaries.add("webhook_userinfo", URL_USER_PASSWORD)
    add_admin(canaries, client, admin)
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
        ok(client.get("/api/v1/alerts/channels"))
        for item in ok(client.get("/api/v1/alerts")).json()["items"]:
            ok(client.get(f"/api/v1/alerts/{item['id']}"))
        received = received_parts(rx.requests, channel_label)

    # Every secret reached its receiver.
    paths = [r.path for r in rx.requests]
    assert any(p == f"/bot{TELEGRAM_TOKEN}/sendMessage" for p in paths)
    hooks = [r for r in rx.requests if r.path.startswith(f"/hook/{URL_PATH_TOKEN}?apikey=")]
    assert hooks and all(r.headers.get("X-Api-Key") == HEADER_VALUE for r in hooks)
    assert all(r.headers.get("Authorization", "").startswith("Basic ") for r in hooks)
    with session_of(client) as db:
        errors = [d.last_error for d in db(select(AlertDelivery))]
    assert any(errors), "no delivery failed"

    assert {channel_label(r) for r in rx.requests} == {"telegram", "hook"}
    scan = Scan(canaries)
    scan.add_many("receiver", received)
    collect_common(scan, client, database_url, caplog, capfd, rec)
    scan.assert_clean(CHANNEL_RULES)


def test_receiver_rules_place_each_secret() -> None:
    """The receiver rules allow a secret only in its own place: not in a body, not in another
    header, not in another channel's or ping's request."""
    host = {"Host": "127.0.0.1"}
    requests = [
        Received("POST", f"/bot{TELEGRAM_TOKEN}/sendMessage", host, b"{}"),
        Received("POST", f"/hook/{URL_PATH_TOKEN}", {"X-Api-Key": HEADER_VALUE}, b"{}"),
        Received("POST", f"/bot{TELEGRAM_TOKEN}/sendMessage", host, URL_PATH_TOKEN.encode()),
        Received("POST", f"/hook/{URL_PATH_TOKEN}", {"X-Other": HEADER_VALUE}, b"{}"),
        Received("POST", f"/hook/{URL_PATH_TOKEN}", host, TELEGRAM_TOKEN.encode()),
        Received("GET", f"/api/push/{PING_OK_TOKEN}?m={PING_KO_TOKEN}", host, b""),
        Received("GET", f"/api/push/{PING_KO_TOKEN}", host, PING_OK_TOKEN.encode()),
    ]
    canaries = Canaries()
    canaries.add("telegram_token", TELEGRAM_TOKEN)
    canaries.add("webhook_header", HEADER_VALUE)
    canaries.add("webhook_url_token", URL_PATH_TOKEN)
    canaries.add("ping_success_token", PING_OK_TOKEN)
    canaries.add("ping_failure_token", PING_KO_TOKEN)

    def label(req: Received) -> str:
        return channel_label(req) if channel_label(req) != "other" else ping_label(req)

    scan = Scan(canaries)
    scan.add_many("receiver", received_parts(requests, label))
    hits = sorted(str(h) for h in scan.hits(any_of(CHANNEL_RULES, PING_RULES)))
    assert hits == [
        "ping_failure_token in receiver at 5 ping-ok line (raw)",
        "ping_success_token in receiver at 6 ping-ko body (raw)",
        "telegram_token in receiver at 4 hook body (raw)",
        "webhook_header in receiver at 3 hook header x-other (raw)",
        "webhook_url_token in receiver at 2 telegram body (raw)",
    ]


# --- a round with heartbeat pings, backups and restores -----------------------------------------


def _wait_run(client: TestClient, run_id: str, timeout: float = 30.0) -> dict[str, Any]:
    run: dict[str, Any] = {}

    def finished() -> bool:
        nonlocal run
        run = ok(client.get(f"/api/v1/schedule-runs/{run_id}")).json()
        return bool(run["status"] != "running" and run["ping_status"] not in ("pending",))

    wait_until(finished, timeout)
    return run


def ping_label(req: Received) -> str:
    if req.path.startswith(f"/api/push/{PING_OK_TOKEN}"):
        return "ping-ok"
    if req.path.startswith(f"/api/push/{PING_KO_TOKEN}"):
        return "ping-ko"
    return "other"


# Each ping token in the request line of its own ping only; the failure address's userinfo
# in that ping's Authorization header only.
PING_RULES = any_of(
    rule("ping_success_token", "receiver", r"\d+ ping-ok line"),
    rule("ping_failure_token", "receiver", r"\d+ ping-ko line"),
    rule("ping_userinfo", "receiver", r"\d+ ping-ko header authorization"),
)
# Revealed definitions: the answer of the reveal route only.
REVEAL_RULE = rule(
    "definition_value", "responses", r"POST /api/v1/stacks/[0-9a-f-]+/definitions/\d+/reveal body"
)
# GET routes the round flow has no ids for.
ROUND_UNREACHED = {
    "/api/v1/portainer-instances/{instance_id}/backups",
    "/api/v1/portainer-instances/{instance_id}/environments",
    # Phase 2: no migration in this flow (tests/test_migration_secrets.py crawls with one).
    "/api/v1/migrations/{migration_id}",
}


def test_round_backup_restore_secrets(
    capfd: pytest.CaptureFixture[str],
    env: BackupEnv,
    node: EnrolledNode,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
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
    canaries.add("ping_success_token", PING_OK_TOKEN)
    canaries.add("ping_failure_token", PING_KO_TOKEN)
    canaries.add("ping_userinfo", PING_KO_PASSWORD)
    canaries.add("definition_value", *sx.ALL)
    canaries.add("repository_password", password(env))
    canaries.add_binary("node_private_key", node.key.private_numbers().private_value.to_bytes(32))
    add_admin(canaries, client, env.admin)
    rec = Recorder()
    rec.attach(client)
    with fake_receiver() as rx, agent_session(env.agent, node) as (ws, _welcome):
        setup_node(env, ws)
        stack_id = env.stacks["compose:example"]["id"]
        # The definitions the agent sent carry the definition canaries (all but the Portainer
        # ones), central kept them, and they come back only through the reveal route.
        portainer_only = {sx.PORTAINER_ENV_SECRET, sx.PEM_SECRET}
        expected = [v for v in sx.ALL if v not in portainer_only]
        sent = b"".join(result.SerializeToString() for result in READS.values())
        absent = [sx.ALL.index(v) for v in expected if v.encode() not in sent]
        assert absent == [], f"definition canaries not sent (positions in sx.ALL): {absent}"
        contents: list[str] = []
        for stack in env.stacks.values():
            base_url = f"/api/v1/stacks/{stack['id']}/definitions"
            versions = ok(client.get(base_url)).json()
            assert versions, stack["key"]
            for v in versions:
                ok(client.get(f"{base_url}/{v['version']}"))
                r = client.post(
                    f"{base_url}/{v['version']}/reveal", headers=step_up(env.c, env.admin.secret)
                )
                contents += [part["content"] for part in ok(r).json()["parts"]]
        stored = "\n".join(contents)
        absent = [sx.ALL.index(v) for v in expected if v not in stored]
        assert absent == [], f"definition canaries not kept (positions in sx.ALL): {absent}"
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
        ok(client.patch(f"/api/v1/schedules/{sid}", json={"name": "renamed-example"}))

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
            ok(client.get(f"/api/v1{path}"))
        ok(client.get("/api/v1/schedule-runs"))
        ok(client.get(f"/api/v1/operations/{op.operation_id}"))
        ok(client.get(f"/api/v1/operations/{op.operation_id}/logs"))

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
        # A restore runs several steps on the node: slow on a loaded machine.
        pump([agent], lambda: restore_state(rid2)["run_state"] in ("succeeded", "failed"), 60)
        assert restore_state(rid2)["run_state"] == "succeeded"
        data = agent.of_type("restore.data")
        assert data and all(o.restore_data.repository.password == password(env) for o in data)
        ok(client.get("/api/v1/restores"))
        for restore_id in (rid, rid2):
            ok(client.get(f"/api/v1/restores/{restore_id}"))
        for item in ok(client.get("/api/v1/alerts")).json()["items"]:
            ok(client.get(f"/api/v1/alerts/{item['id']}"))
        with observer(client, env.c, env.admin, rec, canaries) as obs:
            crawl_both(client, obs, unreached=ROUND_UNREACHED)
        assert runtime.restores is not None
        call(client, runtime.restores.close)
        received = received_parts(rx.requests, ping_label)

    labels = [ping_label(req) for req in rx.requests]
    assert "ping-ok" in labels and "ping-ko" in labels and "other" not in labels
    ko = [req for req in rx.requests if ping_label(req) == "ping-ko"]
    assert all(req.headers.get("Authorization", "").startswith("Basic ") for req in ko)
    with session_of(client) as db:
        alerts = db(select(Alert))
    assert alerts, "no alert raised"

    scan = Scan(canaries)
    scan.add_many("receiver", received)
    collect_common(scan, client, database_url, caplog, capfd, rec)
    scan.assert_clean(any_of(PING_RULES, REVEAL_RULE, ACCOUNT_RULES))


# --- catalog copy ------------------------------------------------------------------------------


@needs_restic
async def test_catalog_copy_secrets(
    capfd: pytest.CaptureFixture[str],
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    database_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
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
    canaries.add_binary("master_key", rfx.MASTER)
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
    scan.add_many("log", log_texts([*caplog.get_records("setup"), *caplog.records]))
    out, err = capfd.readouterr()
    scan.add("stderr", "stdout", out)
    scan.add("stderr", "stderr", err)
    scan.add_many("db", await dump_tables(database_url))
    scan.add_many("db_file", sqlite_files(database_url))
    scan.assert_clean()
