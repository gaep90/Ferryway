"""Nodes: enrolment API and endpoint, certificates, channel, revocation, removal, monitor."""

import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from starlette.websockets import WebSocketDisconnect

from ferryway_central import alerts
from ferryway_central.agent_api import HEADER_PROXY_AUTH
from ferryway_central.api import nodes as nodes_api
from ferryway_central.channel import handler, identity, protocol, registry, renewal
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Certificate, EnrollmentToken, Node
from ferryway_central.db.models_alerts import Alert
from ferryway_central.nodes import enrollment, management
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.security import pki
from tests.agents import (
    Closed,
    add_node,
    agent_client,
    channel,
    connect,
    create_enrollment,
    enroll,
    expect_frame,
    expect_refused,
    hello,
    new_csr,
    recv,
    send,
    wait_until,
)
from tests.agents import identity as identity_headers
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

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, TestClient, Admin]]:
    """Running central with the admin logged in, and a client of the internal app."""
    caplog.set_level(logging.INFO)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        with agent_client(client) as agent:
            yield client, agent, admin


def rows(client: TestClient, statement: Any) -> list[Any]:
    with session_of(client) as db:
        return db(statement)


def node_json(client: TestClient, node_id: str) -> dict[str, Any]:
    r = client.get(f"/api/v1/nodes/{node_id}")
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


# --- enrolment ----------------------------------------------------------------------------


def test_enrollment_response_and_command(
    env: tuple[TestClient, TestClient, Admin], c: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    client, _agent, admin = env
    body = create_enrollment(client, c, admin, "node-example")
    token = body["token"]
    assert len(token) == 43  # 32 bytes, base64url without padding
    assert body["agent_url"] == "https://central.example.test:8443"
    ca = rows(client, select(Certificate))  # no node certificate yet
    assert ca == []
    command = body["command"]
    for part in (
        "docker run -d",
        "--restart unless-stopped",
        "--read-only",
        "--security-opt no-new-privileges",
        "--cap-drop ALL",
        "-v /var/run/docker.sock:/var/run/docker.sock",
        "ferryway-agent-state:/state",
        "FERRYWAY_CENTRAL_URL=https://central.example.test:8443",
        f"FERRYWAY_ENROLL_TOKEN={token}",
        f"FERRYWAY_CA_FINGERPRINT={body['ca_fingerprint']}",
        "ferryway-agent:dev",
    ):
        assert part in command
    row = rows(client, select(EnrollmentToken))[0]
    assert row.token_hash != token and token not in row.token_hash
    assert row.expires_at - c.now == timedelta(minutes=15)
    # The token appears nowhere but in the one-time response.
    entries = rows(client, select(AuditEntry).where(AuditEntry.action == "node.enrollment_create"))
    assert len(entries) == 1 and token not in str(entries[0].detail)
    assert token not in caplog.text
    assert token not in client.get("/api/v1/audit/export?format=json").text
    # A new enrolment for a name still pending replaces the earlier token.
    again = create_enrollment(client, c, admin, "node-example")
    assert again["token"] != token
    by_hash = {r.token_hash: r for r in rows(client, select(EnrollmentToken))}
    assert by_hash[hashlib.sha256(token.encode()).hexdigest()].expires_at == c.now
    with agent_client(client) as agent:
        assert enroll(agent, token, new_csr()[1]).status_code == 401
        assert enroll(agent, again["token"], new_csr()[1]).status_code == 200
    # Name of a live node, invalid name.
    r = client.post(
        "/api/v1/nodes/enrollment", json={"name": "node-example"}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 409 and r.json()["code"] == "name_taken"
    r = client.post(
        "/api/v1/nodes/enrollment", json={"name": "bad name"}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 422 and r.json()["code"] == "name_invalid"


def test_enrollment_needs_admin_but_no_code(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, _agent, admin = env
    r = client.post("/api/v1/nodes/enrollment", json={"name": "node-example"})
    assert r.status_code == 201, r.text
    r = client.post(
        "/api/v1/users",
        json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201
    with other_client(client, headers=dict(CSRF)) as obs:
        secret, _ = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        assert obs.get("/api/v1/nodes").status_code == 200
        assert obs.get("/api/v1/settings/nodes").status_code == 200
        r = obs.post(
            "/api/v1/nodes/enrollment", json={"name": "node-example"}, headers=step_up(c, secret)
        )
        assert r.status_code == 403
        r = obs.patch(
            "/api/v1/settings/nodes",
            json={"cert_lifetime_seconds": 600},
            headers=step_up(c, secret),
        )
        assert r.status_code == 403


def test_enroll_valid_and_certificate_fields(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    body = create_enrollment(client, c, admin, "node-example")
    _key, csr = new_csr()
    r = enroll(agent, body["token"], csr)
    assert r.status_code == 200, r.text
    out = r.json()
    cert = x509.load_pem_x509_certificate(out["certificate_pem"].encode())
    ca = x509.load_pem_x509_certificate(out["ca_pem"].encode())
    assert pki.fingerprint(ca) == body["ca_fingerprint"]
    cert.verify_directly_issued_by(ca)
    node_id = out["node_id"]
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == node_id
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.UniformResourceIdentifier) == [
        f"urn:ferryway:node:{node_id}"
    ]
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert 0 < cert.serial_number < 2**128
    assert cert.not_valid_after_utc - c.now == timedelta(days=90)
    stored = rows(client, select(Certificate))
    assert len(stored) == 1
    assert stored[0].status == "active"
    assert stored[0].serial == format(cert.serial_number, "x")
    assert stored[0].fingerprint_sha256 == pki.fingerprint(cert)
    token = rows(client, select(EnrollmentToken))[0]
    assert token.used_at is not None and str(token.node_id) == node_id
    node = node_json(client, node_id)
    assert node["name"] == "node-example" and node["status"] == "active"
    assert node["connected"] is False and node["reachable"] is False
    assert node["agent_version"] == "0.0.0-test" and node["docker_version"] == "29.1.0"
    assert node["certificate"]["serial"] == stored[0].serial
    assert [n["id"] for n in client.get("/api/v1/nodes").json()] == [node_id]
    audit = rows(client, select(AuditEntry).where(AuditEntry.action == "node.enroll"))
    assert [a.outcome for a in audit] == ["success"]
    assert audit[0].ip == "192.0.2.10"


def _refusals(client: TestClient) -> list[str]:
    entries = rows(
        client,
        select(AuditEntry)
        .where(AuditEntry.action == "node.enroll", AuditEntry.outcome == "failure")
        .order_by(AuditEntry.at),
    )
    return [e.detail["reason"] for e in entries]


def test_enroll_reused_wrong_and_expired_tokens(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    body = create_enrollment(client, c, admin, "node-a")
    _key, csr = new_csr()
    assert enroll(agent, body["token"], csr).status_code == 200
    # Reused token.
    r = enroll(agent, body["token"], new_csr()[1])
    assert r.status_code == 401
    generic = r.json()["detail"]
    # Wrong token: same answer.
    r = enroll(agent, "x" * 43, csr)
    assert r.status_code == 401 and r.json()["detail"] == generic
    # Expired token: refused and burnt.
    expired = create_enrollment(client, c, admin, "node-b")
    c.advance(minutes=16)
    r = enroll(agent, expired["token"], new_csr()[1])
    assert r.status_code == 401 and r.json()["detail"] == generic
    burnt = rows(client, select(EnrollmentToken).where(EnrollmentToken.name == "node-b"))[0]
    assert burnt.used_at is not None and burnt.node_id is None
    assert len(rows(client, select(Node))) == 1
    assert _refusals(client) == ["token_used", "token_unknown", "token_expired"]


def test_enroll_invalid_request_burns_token(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    body = create_enrollment(client, c, admin, "node-example")
    r = enroll(agent, body["token"], "not a CSR")
    assert r.status_code == 401
    r = enroll(agent, body["token"], new_csr()[1])  # the token is gone now
    assert r.status_code == 401
    r = agent.post("/agent/v1/enroll", content=b"{not json")
    assert r.status_code == 401
    assert _refusals(client) == ["csr_invalid", "token_used", "request_invalid"]
    assert rows(client, select(Node)) == []


def test_enroll_rate_limit(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    _client, agent, _admin = env
    csr = new_csr()[1]
    for _ in range(10):
        assert enroll(agent, "y" * 43, csr, ip="192.0.2.20").status_code == 401
    r = enroll(agent, "y" * 43, csr, ip="192.0.2.20")
    assert r.status_code == 429 and r.headers["Retry-After"] == "60"
    assert enroll(agent, "y" * 43, csr, ip="192.0.2.21").status_code == 401
    c.advance(seconds=61)
    assert enroll(agent, "y" * 43, csr, ip="192.0.2.20").status_code == 401


def test_cert_lifetime_setting(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    r = client.patch(
        "/api/v1/settings/nodes",
        json={"cert_lifetime_seconds": 60},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 422
    r = client.patch(
        "/api/v1/settings/nodes",
        json={"cert_lifetime_seconds": 600},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200 and r.json()["cert_lifetime_seconds"] == 600
    node = add_node(client, agent, c, admin)
    cert = x509.load_pem_x509_certificate(node.cert_pem.encode())
    assert cert.not_valid_after_utc - c.now == timedelta(seconds=600)


# --- channel ------------------------------------------------------------------------------


def test_channel_hello_welcome_heartbeat(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        welcome = connect(ws, docker_api_version="1.52")
        assert welcome.protocol_version == 1
        assert welcome.node_id == node.node_id
        assert welcome.central_time_unix_ms == int(c.now.timestamp() * 1000)
        send(ws, pb.Frame(resync=pb.Resync()))
        out = node_json(client, node.node_id)
        assert out["connected"] and out["reachable"]
        assert out["docker_api_version"] == "1.52" and out["protocol_version"] == 1
        assert out["agent_outdated"] is False
        agent_ms = int(c.now.timestamp() * 1000) + 120_000  # agent clock 2 minutes ahead
        send(
            ws,
            pb.Frame(
                heartbeat=pb.Heartbeat(
                    docker=pb.DockerHealth(reachable=False, error="socket not reachable"),
                    agent_time_unix_ms=agent_ms,
                )
            ),
        )
        wait_until(
            lambda: node_json(client, node.node_id)["docker_reachable"] is False,
        )
        out = node_json(client, node.node_id)
        assert out["docker_error"] == "socket not reachable"
        assert out["clock_skew_ms"] == 120_000 and out["clock_skew_warning"] is True
    wait_until(lambda: not node_json(client, node.node_id)["connected"])
    # The row is updated by a task started when the connection closes, just after.
    wait_until(lambda: rows(client, select(Node))[0].connected is False)


def test_channel_refuses_unknown_certificates(env: tuple[TestClient, TestClient, Admin]) -> None:
    _client, agent, _admin = env
    for fingerprint in (None, "ab" * 32, identity.EMPTY_SHA256):
        with channel(agent, fingerprint) as ws:
            expect_refused(ws, pb.REFUSED_REASON_UNKNOWN_NODE, protocol.CLOSE_REFUSED)


def test_identity_headers_ignored_on_public_port(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    headers = {
        "X-Ferryway-Client-Verified": "1",
        "X-Ferryway-Client-Fingerprint": node.fingerprint,
    }
    assert client.post("/agent/v1/enroll", json={}, headers=headers).status_code == 404
    assert client.get("/agent/v1/channel", headers=headers).status_code == 404
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/agent/v1/channel", headers=headers),
    ):
        pass
    with other_client(client, headers=dict(CSRF)) as anonymous:
        assert anonymous.get("/api/v1/nodes", headers=headers).status_code == 401
    # And the public API is not served on the internal port.
    assert agent.get("/api/v1/nodes").status_code == 404


def test_version_refusal(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        send(ws, hello(versions=(2, 3)))
        detail = expect_refused(
            ws, pb.REFUSED_REASON_PROTOCOL_VERSION, protocol.CLOSE_PROTOCOL_VERSION
        )
    assert detail == "agent speaks [2, 3], central speaks [1]; update the agent"
    out = node_json(client, node.node_id)
    assert out["protocol_version"] == 3 and out["connected"] is False


def test_hello_required_first(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        send(ws, pb.Frame(heartbeat=pb.Heartbeat()))
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == protocol.CLOSE_PROTOCOL_ERROR
    with channel(agent, node.fingerprint) as ws:
        ws.send_text("hello")
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == protocol.CLOSE_UNSUPPORTED_DATA
    monkeypatch.setattr(protocol, "HELLO_TIMEOUT", timedelta(seconds=0.2))
    with channel(agent, node.fingerprint) as ws:
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == protocol.CLOSE_HELLO_TIMEOUT


def test_superseding_connection(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    hub = client.app.state.runtime.channels  # type: ignore[attr-defined]
    with channel(agent, node.fingerprint) as old:
        connect(old)
        first = hub.get(uuid.UUID(node.node_id))
        with channel(agent, node.fingerprint) as new:
            connect(new)
            expect_refused(old, pb.REFUSED_REASON_SUPERSEDED, protocol.CLOSE_SUPERSEDED)
            current = hub.get(uuid.UUID(node.node_id))
            assert current is not None and current is not first and current.id != first.id
            # The old connection closing does not mark the node disconnected.
            wait_until(lambda: hub.get(current.node_id) is current)
            out = node_json(client, node.node_id)
            assert out["connected"] is True and out["reachable"] is True
            assert rows(client, select(Node))[0].connected is True
            send(new, pb.Frame(resync=pb.Resync()))
    wait_until(lambda: rows(client, select(Node))[0].connected is False)
    assert hub.get(current.node_id) is None


def test_revocation_closes_live_channel_and_delete(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    url = f"/api/v1/nodes/{node.node_id}"
    r = client.request("DELETE", url, json={"name": node.name}, headers=step_up(c, admin.secret))
    assert r.status_code == 409 and r.json()["code"] == "not_revoked"
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        r = client.post(
            f"{url}/revoke", json={"name": "other-name"}, headers=step_up(c, admin.secret)
        )
        assert r.status_code == 422 and r.json()["code"] == "name_mismatch"
        r = client.post(f"{url}/revoke", json={"name": node.name}, headers=step_up(c, admin.secret))
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "revoked" and r.json()["connected"] is False
        expect_refused(ws, pb.REFUSED_REASON_REVOKED, protocol.CLOSE_REFUSED)
    with channel(agent, node.fingerprint) as ws:
        expect_refused(ws, pb.REFUSED_REASON_REVOKED, protocol.CLOSE_REFUSED)
    assert [cert.status for cert in rows(client, select(Certificate))] == ["revoked"]
    r = client.post(f"{url}/revoke", json={"name": node.name}, headers=step_up(c, admin.secret))
    assert r.status_code == 409
    r = client.request("DELETE", url, json={"name": node.name}, headers=step_up(c, admin.secret))
    assert r.status_code == 200, r.text
    assert r.json()["removal_command"].startswith("docker rm -f ferryway-agent")
    assert client.get(url).status_code == 404
    assert client.get("/api/v1/nodes").json() == []
    kept = rows(client, select(Node))
    assert len(kept) == 1 and kept[0].deleted_at is not None
    actions = [
        e.action for e in rows(client, select(AuditEntry).where(AuditEntry.action.like("node.%")))
    ]
    assert "node.revoke" in actions and "node.delete" in actions
    # The name can be used again.
    add_node(client, agent, c, admin, name=node.name)


def test_reachability_timing_and_alert(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    calls: list[tuple[str, Any]] = []
    real = alerts.node_unreachable

    # The real hook: the monitor raises the alert only while none is open in the database.
    async def node_unreachable(db: Any, n: Any, since: Any) -> Any:
        calls.append((n.name, since))
        return await real(db, n, since)

    monkeypatch.setattr(alerts, "node_unreachable", node_unreachable)
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    portal = client.portal
    assert portal is not None
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        start = c.now
        c.advance(seconds=89)
        assert node_json(client, node.node_id)["reachable"] is True
        c.advance(seconds=2)
        assert node_json(client, node.node_id)["reachable"] is False
        portal.call(monitor.tick)
        assert calls == []
        c.advance(seconds=9 * 60 + 58)
        portal.call(monitor.tick)
        assert calls == []
        c.advance(seconds=2)
        portal.call(monitor.tick)
        assert calls == [("node-example", start + timedelta(seconds=90))]
        portal.call(monitor.tick)
        assert len(calls) == 1  # once per episode
        send(ws, pb.Frame(heartbeat=pb.Heartbeat()))
        wait_until(lambda: node_json(client, node.node_id)["reachable"])
        portal.call(monitor.tick)
    # Reachable again: the condition ended, so the alert closes as resolved.
    (alert,) = rows(client, select(Alert).where(Alert.event == "node_unreachable"))
    assert (alert.status, alert.closed_by) == ("closed", "system")


def test_alerts_of_a_removed_node_close_as_no_longer_monitored(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, _agent, _admin = env
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    removed = f"node:{uuid.uuid4()}"  # a node that was deleted (or revoked: not active)

    async def raise_both() -> None:
        async with runtime.session_factory.begin() as db:
            await alerts.raise_alert(db, "node_unreachable", removed, {"node": "gone-example"})
            await alerts.raise_alert(
                db, "certificate_not_renewed", removed, {"node": "gone-example"}
            )

    assert client.portal is not None
    client.portal.call(raise_both)
    client.portal.call(monitor.tick)
    found = {(a.event, a.status, a.closed_by) for a in rows(client, select(Alert))}
    # Not "resolved": the node did not come back, it is no longer monitored.
    assert found == {
        ("node_unreachable", "closed", "gone"),
        ("certificate_not_renewed", "closed", "gone"),
    }


def test_certificate_expiry_alert(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    calls: list[str] = []
    real = alerts.certificate_not_renewed

    async def certificate_not_renewed(db: Any, node: Any, cert: Any) -> Any:
        calls.append(cert.serial)
        return await real(db, node, cert)

    monkeypatch.setattr(alerts, "certificate_not_renewed", certificate_not_renewed)
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    add_node(client, agent, c, admin)
    assert client.portal is not None
    client.portal.call(monitor.tick)
    assert calls == []
    c.advance(days=77)
    client.portal.call(monitor.tick)
    client.portal.call(monitor.tick)
    assert len(calls) == 1


# --- renewal ------------------------------------------------------------------------------


def _renew(ws: Any, csr: str) -> pb.NewCertificate:
    send(ws, pb.Frame(certificate_renewal_request=pb.CertificateRenewalRequest(csr_pem=csr)))
    return expect_frame(ws, "new_certificate").new_certificate


def _statuses(client: TestClient) -> list[str]:
    return [cert.status for cert in rows(client, select(Certificate).order_by(Certificate.id))]


def test_renewal_state_machine(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    c.advance(days=61)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        first = _renew(ws, new_csr()[1])
        assert _statuses(client) == ["active", "pending"]
        c.advance(minutes=10)
        second = _renew(ws, new_csr()[1])  # retry with a new key: the first one is dropped
        assert _statuses(client) == ["active", "superseded", "pending"]
        assert second.serial != first.serial
        assert second.not_after_unix_ms == int((c.now + timedelta(days=90)).timestamp() * 1000)
        cert = x509.load_pem_x509_certificate(second.certificate_pem.encode())
        assert format(cert.serial_number, "x") == second.serial
        assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == node.node_id
        # Unknown serial: ignored, the channel stays open.
        send(ws, pb.Frame(certificate_installed=pb.CertificateInstalled(serial=first.serial)))
        send(ws, pb.Frame(certificate_installed=pb.CertificateInstalled(serial=second.serial)))
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == protocol.CLOSE_NORMAL
    assert _statuses(client) == ["superseded", "superseded", "active"]
    with channel(agent, node.fingerprint) as ws:
        expect_refused(ws, pb.REFUSED_REASON_UNKNOWN_NODE, protocol.CLOSE_REFUSED)
    with channel(agent, pki.fingerprint(second.certificate_pem)) as ws:
        assert connect(ws).node_id == node.node_id
    assert node_json(client, node.node_id)["certificate"]["serial"] == second.serial
    actions = [e.action for e in rows(client, select(AuditEntry))]
    assert actions.count("node.certificate_issue") == 2
    assert actions.count("node.certificate_renew") == 1


def test_pending_certificate_activated_on_connect(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    c.advance(days=61)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        new = _renew(ws, new_csr()[1])
    # CertificateInstalled never arrived (for example the central restarted). The certificate
    # is activated only once Hello succeeded: not by a connection that never says Hello.
    renewed = pki.fingerprint(new.certificate_pem)
    with channel(agent, renewed) as ws:
        pass
    assert _statuses(client) == ["active", "pending"]
    with channel(agent, node.fingerprint) as old, channel(agent, renewed) as ws:
        connect(old)
        connect(ws)
        # The connection with the superseded certificate is closed in the same step.
        expect_refused(old, pb.REFUSED_REASON_SUPERSEDED, protocol.CLOSE_SUPERSEDED)
    assert _statuses(client) == ["superseded", "active"]


def test_hello_with_a_certificate_replaced_meanwhile(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    c.advance(days=61)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        new = _renew(ws, new_csr()[1])
    # Identified with the old certificate, Hello only after the renewed one was activated.
    hub = client.app.state.runtime.channels  # type: ignore[attr-defined]
    with (
        channel(agent, node.fingerprint) as old,
        channel(agent, pki.fingerprint(new.certificate_pem)) as ws,
    ):
        connect(ws)
        current = hub.get(uuid.UUID(node.node_id))
        send(old, hello())
        detail = expect_refused(old, pb.REFUSED_REASON_UNKNOWN_NODE, protocol.CLOSE_REFUSED)
        assert "replaced" in detail
        assert hub.get(uuid.UUID(node.node_id)) is current  # the new connection stays
    assert _statuses(client) == ["superseded", "active"]


def test_renewed_certificate_activated_by_the_old_connection_before_hello(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent reconnects with the renewed certificate (identified as pending) before the
    central handled CertificateInstalled on the previous connection; Hello then finds it
    active and must be accepted, not refused (the agent would roll back to the old pair)."""
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    c.advance(days=61)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    seen: list[identity.Identity | identity.Refusal] = []
    real_identify = identity.identify

    async def recording_identify(*args: Any) -> identity.Identity | identity.Refusal:
        found = await real_identify(*args)
        seen.append(found)
        return found

    monkeypatch.setattr(identity, "identify", recording_identify)
    with channel(agent, node.fingerprint) as old:
        connect(old)
        new = _renew(old, new_csr()[1])
        with channel(agent, pki.fingerprint(new.certificate_pem)) as ws:
            wait_until(lambda: len(seen) == 2)
            assert isinstance(seen[1], identity.Identity) and seen[1].pending
            send(old, pb.Frame(certificate_installed=pb.CertificateInstalled(serial=new.serial)))
            closed = recv(old)
            assert isinstance(closed, Closed) and closed.code == protocol.CLOSE_NORMAL
            assert _statuses(client) == ["superseded", "active"]
            assert connect(ws).node_id == node.node_id
    assert _statuses(client) == ["superseded", "active"]
    assert node_json(client, node.node_id)["certificate"]["serial"] == new.serial


def test_renewal_with_invalid_csr(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    c.advance(days=61)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        send(
            ws,
            pb.Frame(certificate_renewal_request=pb.CertificateRenewalRequest(csr_pem="nope")),
        )
        send(ws, pb.Frame(resync=pb.Resync()))
        wait_until(
            lambda: any(
                e.outcome == "failure"
                for e in rows(
                    client, select(AuditEntry).where(AuditEntry.action == "node.certificate_issue")
                )
            ),
        )
    assert _statuses(client) == ["active"]


# --- hardening (stage 3 review) -------------------------------------------------------------


def test_internal_port_needs_the_proxy_secret(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    agent_app = client.app.state.agent_app  # type: ignore[attr-defined]
    forged = {**identity_headers(node.fingerprint)}
    for secret in (None, "x" * 43, agent_app.state.proxy_secret + "x"):
        headers = dict(forged)
        if secret is not None:
            headers[HEADER_PROXY_AUTH] = secret
        with TestClient(agent_app, base_url="http://other-peer.internal:8081") as other:
            other.portal = client.portal
            r = other.post("/agent/v1/enroll", json={}, headers=headers)
            assert r.status_code == 403
            with (
                pytest.raises(WebSocketDisconnect),
                other.websocket_connect("/agent/v1/channel", headers=headers),
            ):
                pass
            other.portal = None
    # The proxy secret lives in a 0600 file next to the agent port certificate.
    settings = client.app.state.runtime.settings  # type: ignore[attr-defined]
    path = settings.agent_endpoint_dir / "proxy.secret"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_text() == agent_app.state.proxy_secret


def test_enroll_cleans_agent_text(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    body = create_enrollment(client, c, admin, "node-example")
    r = agent.post(
        "/agent/v1/enroll",
        json={
            "token": body["token"],
            "csr_pem": new_csr()[1],
            "agent_version": "0.0.0\u0000-test‮",
            "docker_version": "\u000029.1.0",
            "architecture": "amd\u000764",
        },
    )
    assert r.status_code == 200, r.text
    stored = rows(client, select(Node))[0]
    assert stored.agent_version == "0.0.0-test"
    assert stored.docker_version == "29.1.0" and stored.architecture == "amd64"
    assert protocol.clean_text(" a\tb\x00 ", 64) == "ab"
    # A token that cannot be a real one (lone surrogate, not base64url): refused, not a 500.
    for token in ("\ud800", "a b", "\u00e9"):
        raw = json.dumps({"token": token, "csr_pem": "x"})  # ASCII, \ud800 escaped
        r = agent.post("/agent/v1/enroll", content=raw.encode())
        assert r.status_code == 401, (token.encode("unicode_escape"), r.status_code)


def test_enroll_database_error_is_refused_and_audited(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    body = create_enrollment(client, c, admin, "node-example")

    async def broken(*_a: Any, **_kw: Any) -> Any:
        raise DBAPIError("INSERT", {}, Exception("value refused"))

    monkeypatch.setattr(enrollment, "enroll", broken)
    r = enroll(agent, body["token"], new_csr()[1])
    assert r.status_code == 401
    assert rows(client, select(EnrollmentToken))[0].used_at is not None
    refusals = rows(
        client,
        select(AuditEntry).where(
            AuditEntry.action == "node.enroll", AuditEntry.outcome == "failure"
        ),
    )
    assert [e.detail["reason"] for e in refusals] == ["database_error"]


def test_enroll_has_no_global_limit(env: tuple[TestClient, TestClient, Admin]) -> None:
    _client, agent, _admin = env
    csr = new_csr()[1]
    for i in range(30):
        for _ in range(5):
            assert enroll(agent, "y" * 43, csr, ip=f"198.51.100.{i}").status_code == 401
    assert enroll(agent, "y" * 43, csr, ip="203.0.113.1").status_code == 401


def test_hello_with_absurd_versions(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        send(ws, hello(versions=(2**32 - 1, *range(100, 140)), agent_version="x\u0000y"))
        detail = expect_refused(
            ws, pb.REFUSED_REASON_PROTOCOL_VERSION, protocol.CLOSE_PROTOCOL_VERSION
        )
    assert "4294967295" not in detail and len(detail) < 200
    out = node_json(client, node.node_id)
    assert out["protocol_version"] == 114 and out["agent_version"] == "xy"


def test_frame_rate_limit(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    monkeypatch.setattr(handler, "MAX_FRAMES_PER_WINDOW", 5)
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        for _ in range(6):
            send(ws, pb.Frame(resync=pb.Resync()))
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == handler.CLOSE_POLICY_VIOLATION


def test_byte_budget_and_hello_size(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    # Hello has a much smaller size limit than other frames.
    with channel(agent, node.fingerprint) as ws:
        send(ws, hello(agent_version="x" * (protocol.MAX_HELLO_BYTES + 1)))
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == protocol.CLOSE_TOO_BIG
    monkeypatch.setattr(handler, "MAX_BYTES_PER_WINDOW", 1000)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        big = pb.Frame(resync=pb.Resync(entries=[pb.JournalEntry(operation_id="o" * 600)]))
        send(ws, big)
        send(ws, big)
        closed = recv(ws)
        assert isinstance(closed, Closed) and closed.code == handler.CLOSE_POLICY_VIOLATION


def test_unregistered_connections_per_certificate_capped(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    other = add_node(client, agent, c, admin, "node-example-2")
    hub = client.app.state.runtime.channels  # type: ignore[attr-defined]
    with channel(agent, node.fingerprint) as registered:
        connect(registered)
        # Registered connections do not count: two more that never say Hello are admitted...
        with channel(agent, node.fingerprint), channel(agent, node.fingerprint):
            wait_until(lambda: hub._unregistered.get(node.fingerprint) == 2)
            # ...a third one is refused before the handshake completes (HTTP 403).
            with (
                pytest.raises(WebSocketDisconnect),
                channel(agent, node.fingerprint),
            ):
                pass
            # Other certificates are not affected.
            with channel(agent, other.fingerprint) as ws:
                connect(ws)
        wait_until(lambda: node.fingerprint not in hub._unregistered)
        # Once they are gone, a reconnection is admitted and supersedes the registered one.
        with channel(agent, node.fingerprint) as ws:
            connect(ws)
            expect_refused(registered, pb.REFUSED_REASON_SUPERSEDED, protocol.CLOSE_SUPERSEDED)
    # A global cap on open sessions too.
    wait_until(lambda: hub._open_sessions == 0)
    monkeypatch.setattr(registry, "MAX_OPEN_SESSIONS", 1)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        with pytest.raises(WebSocketDisconnect), channel(agent, other.fingerprint):
            pass


def test_last_seen_written_in_batches(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        connected_at = c.now
        c.advance(seconds=3)
        send(ws, pb.Frame(resync=pb.Resync()))
        wait_until(lambda: node_json(client, node.node_id)["last_seen_at"] != _iso(connected_at))
        # The API shows the last frame; the database copy is written every few seconds.
        assert rows(client, select(Node))[0].last_seen_at == connected_at
        c.advance(seconds=10)
        send(ws, pb.Frame(resync=pb.Resync()))
        wait_until(lambda: rows(client, select(Node))[0].last_seen_at == c.now)
        c.advance(seconds=1)
        send(ws, pb.Frame(resync=pb.Resync()))
        wait_until(lambda: node_json(client, node.node_id)["last_seen_at"] == _iso(c.now))
        last = c.now
    wait_until(lambda: rows(client, select(Node))[0].last_seen_at == last)


def _iso(at: Any) -> str:
    return str(at.isoformat()).replace("+00:00", "Z")


def _renewal_refusals(client: TestClient) -> list[str]:
    return [
        e.detail["reason"]
        for e in rows(
            client,
            select(AuditEntry)
            .where(AuditEntry.action == "node.certificate_issue", AuditEntry.outcome == "failure")
            .order_by(AuditEntry.id),
        )
    ]


def test_renewal_throttled(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    renew = pb.Frame(certificate_renewal_request=pb.CertificateRenewalRequest(csr_pem=new_csr()[1]))
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        # Not due yet (two thirds of 90 days, minus an hour of tolerance): nothing issued.
        send(ws, renew)
        wait_until(lambda: _renewal_refusals(client) == ["not_due"])
        # Repeated requests within 10 minutes are dropped without audit entries.
        for _ in range(5):
            send(ws, renew)
        send(ws, pb.Frame(resync=pb.Resync()))
        c.advance(days=60, hours=-2)
        send(ws, renew)
        wait_until(lambda: _renewal_refusals(client) == ["not_due", "not_due"])
        c.advance(hours=1, minutes=30)  # within the tolerance
        _renew(ws, new_csr()[1])
        c.advance(minutes=5)  # same node, a reconnection does not reset the interval
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        send(ws, renew)
        send(ws, pb.Frame(heartbeat=pb.Heartbeat()))
        c.advance(minutes=5)
        _renew(ws, new_csr()[1])
    assert _statuses(client) == ["active", "superseded", "pending"]
    assert _renewal_refusals(client) == ["not_due", "not_due"]
    assert renewal.min_interval(timedelta(seconds=120)) == timedelta(seconds=10)
    assert renewal.early_tolerance(timedelta(seconds=120)) == timedelta(seconds=12)


def test_expired_certificate_on_open_channel(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        c.advance(days=90, minutes=1)
        # A renewal over a connection whose certificate has expired is refused.
        _send_renewal(ws)
        wait_until(lambda: _renewal_refusals(client) == ["certificate_expired"])
        assert client.portal is not None
        client.portal.call(monitor.tick)
        detail = expect_refused(ws, pb.REFUSED_REASON_UNKNOWN_NODE, protocol.CLOSE_REFUSED)
        assert "expired" in detail
    assert _statuses(client) == ["active"]


def _send_renewal(ws: Any) -> None:
    request = pb.CertificateRenewalRequest(csr_pem=new_csr()[1])
    send(ws, pb.Frame(certificate_renewal_request=request))


def test_certificate_alert_window_scales_with_lifetime(
    env: tuple[TestClient, TestClient, Admin], c: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, agent, admin = env
    calls: list[str] = []

    async def certificate_not_renewed(_db: Any, _node: Any, cert: Any) -> None:
        calls.append(cert.serial)

    monkeypatch.setattr(alerts, "certificate_not_renewed", certificate_not_renewed)
    r = client.patch(
        "/api/v1/settings/nodes",
        json={"cert_lifetime_seconds": 600},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200
    add_node(client, agent, c, admin)
    monitor = client.app.state.monitor  # type: ignore[attr-defined]
    assert client.portal is not None
    c.advance(seconds=420)  # renewal due (two thirds), not late yet
    client.portal.call(monitor.tick)
    assert calls == []
    c.advance(seconds=90)  # less than a sixth of the lifetime left
    client.portal.call(monitor.tick)
    assert len(calls) == 1


def test_pending_activation_loses_against_revocation(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    c.advance(days=61)
    login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        new = _renew(ws, new_csr()[1])
    pending = rows(client, select(Certificate).where(Certificate.status == "pending"))[0]

    async def revoke_then_activate() -> bool:
        runtime = client.app.state.runtime  # type: ignore[attr-defined]
        async with runtime.session_factory() as db:
            row = await db.get(Node, uuid.UUID(node.node_id))
            await management.revoke(db, row, c.now)
            await db.commit()
        async with runtime.session_factory() as db:
            row = await db.get(Node, uuid.UUID(node.node_id))
            done = await identity.activate(db, row, pending.id, c.now)
            await db.rollback()
            return bool(done)

    assert client.portal is not None
    assert client.portal.call(revoke_then_activate) is False
    assert _statuses(client) == ["revoked", "revoked"]
    with channel(agent, pki.fingerprint(new.certificate_pem)) as ws:
        expect_refused(ws, pb.REFUSED_REASON_REVOKED, protocol.CLOSE_REFUSED)


def test_revoke_returns_removal_command_and_docker_minimum(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    node = add_node(client, agent, c, admin)
    with channel(agent, node.fingerprint) as ws:
        connect(ws, docker_version="27.5.1")
        assert node_json(client, node.node_id)["docker_outdated"] is True
        send(
            ws,
            pb.Frame(
                heartbeat=pb.Heartbeat(
                    docker=pb.DockerHealth(reachable=True, docker_version="29.1.0")
                )
            ),
        )
        wait_until(lambda: node_json(client, node.node_id)["docker_outdated"] is False)
    r = client.post(
        f"/api/v1/nodes/{node.node_id}/revoke",
        json={"name": node.name},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 200, r.text
    assert r.json()["removal_command"].startswith("docker rm -f ferryway-agent")
    assert not nodes_api.docker_outdated(None) and not nodes_api.docker_outdated("dev")
    assert nodes_api.docker_outdated("v20.10.7") and not nodes_api.docker_outdated("28.0.0")


def test_cert_lifetime_capped_at_90_days(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, _agent, admin = env
    for value, status in ((90 * 86400 + 1, 422), (90 * 86400, 200)):
        r = client.patch(
            "/api/v1/settings/nodes",
            json={"cert_lifetime_seconds": value},
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == status, r.text


def test_another_agent_image_needs_a_code(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    """Every node installs that image and gives it its Docker socket."""
    client, _agent, admin = env
    url, image = "/api/v1/settings/nodes", "registry.example.test/other/agent:9"
    r = client.patch(url, json={"agent_image": image})
    assert (r.status_code, r.json()["code"]) == (403, "step_up_required")
    assert client.get(url).json()["agent_image"] != image
    r = client.patch(url, json={"agent_image": image}, headers=step_up(c, admin.secret))
    assert r.status_code == 200 and r.json()["agent_image"] == image
    assert client.patch(url, json={"agent_image": image}).status_code == 200  # nothing changes
    assert client.patch(url, json={"agent_auto_update": False}).status_code == 200
