"""Helpers for node tests: a fake agent talking to the internal application (port 8081).

The internal proxy is simulated by the identity headers it would forward and its secret.
All values are throwaway test data.
"""

import contextlib
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from ferryway_central.agent_api import HEADER_PROXY_AUTH
from ferryway_central.channel.identity import (
    HEADER_CLIENT_IP,
    HEADER_FINGERPRINT,
    HEADER_SERIAL,
    HEADER_VERIFIED,
)
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.security import pki
from tests.helpers import Admin, Clock, step_up

AGENT_BASE_URL = "http://agent-endpoint.internal:8081"
BUSY_LIMIT = 60.0
"""Longest wait of :func:`recv` for a central whose dispatcher still works (seconds)."""


def new_csr() -> tuple[ec.EllipticCurvePrivateKey, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "node-example")]))
        .sign(key, hashes.SHA256())
    )
    return key, csr.public_bytes(serialization.Encoding.PEM).decode()


@contextmanager
def agent_client(client: TestClient) -> Iterator[TestClient]:
    """Client of the internal application of the running central (same event loop), sending
    the internal proxy's secret like Caddy does."""
    agent_app = client.app.state.agent_app  # type: ignore[attr-defined]
    agent = TestClient(
        agent_app,
        base_url=AGENT_BASE_URL,
        headers={HEADER_PROXY_AUTH: agent_app.state.proxy_secret},
    )
    agent.portal = client.portal
    try:
        yield agent
    finally:
        agent.portal = None
        agent.close()


def create_enrollment(client: TestClient, c: Clock, admin: Admin, name: str) -> dict[str, Any]:
    r = client.post(
        "/api/v1/nodes/enrollment", json={"name": name}, headers=step_up(c, admin.secret)
    )
    assert r.status_code == 201, r.text
    body: dict[str, Any] = r.json()
    return body


ENROLL_INFO = {
    "node_name": "node-example",
    "agent_version": "0.0.0-test",
    "docker_version": "29.1.0",
    "docker_engine_id": "ABCD:EFGH:IJKL",
    "architecture": "amd64",
}


def enroll(agent: TestClient, token: str, csr_pem: str, ip: str = "192.0.2.10") -> Any:
    return agent.post(
        "/agent/v1/enroll",
        json={"token": token, "csr_pem": csr_pem, **ENROLL_INFO},
        headers={HEADER_CLIENT_IP: ip},
    )


@dataclass
class EnrolledNode:
    node_id: str
    name: str
    key: ec.EllipticCurvePrivateKey = field(repr=False)
    cert_pem: str
    fingerprint: str


def add_node(
    client: TestClient, agent: TestClient, c: Clock, admin: Admin, name: str = "node-example"
) -> EnrolledNode:
    body = create_enrollment(client, c, admin, name)
    key, csr = new_csr()
    r = enroll(agent, body["token"], csr)
    assert r.status_code == 200, r.text
    cert_pem = r.json()["certificate_pem"]
    return EnrolledNode(r.json()["node_id"], name, key, cert_pem, pki.fingerprint(cert_pem))


def identity(fingerprint: str | None, serial: str = "1") -> dict[str, str]:
    if fingerprint is None:
        return {}
    return {
        HEADER_VERIFIED: "1",
        HEADER_FINGERPRINT: fingerprint,
        HEADER_SERIAL: serial,
        HEADER_CLIENT_IP: "192.0.2.10",
    }


@contextmanager
def channel(agent: TestClient, fingerprint: str | None) -> Iterator[WebSocketTestSession]:
    with agent.websocket_connect("/agent/v1/channel", headers=identity(fingerprint)) as ws:
        yield ws


def send(ws: WebSocketTestSession, frame: pb.Frame) -> None:
    ws.send_bytes(frame.SerializeToString())


def hello(versions: tuple[int, ...] = (1,), **kw: Any) -> pb.Frame:
    fields = {
        "agent_version": "0.0.0-test",
        "node_name": "node-example",
        "docker_version": "29.1.0",
        "docker_engine_id": "ABCD:EFGH:IJKL",
        "docker_api_version": "1.52",
        "architecture": "amd64",
        **kw,
    }
    return pb.Frame(hello=pb.Hello(protocol_versions=list(versions), **fields))


@dataclass
class Closed:
    code: int
    reason: str = ""


def recv(ws: WebSocketTestSession, timeout: float = 5.0) -> pb.Frame | Closed:
    """Next frame from the central, or :class:`Closed`. Fails when none came within ``timeout``
    seconds and the central's dispatcher has nothing left to do: a loaded machine makes the
    central slower (STATUS.md, 23 Dec), a lost frame is a failure at once."""

    async def _next() -> Any:
        end = anyio.current_time() + BUSY_LIMIT
        while True:
            try:
                with anyio.fail_after(timeout):
                    return await ws._send_rx.receive()
            except TimeoutError:
                runtime = ws.app.state.runtime  # type: ignore[union-attr]
                working = runtime is not None and runtime.ops is not None and runtime.ops._tasks
                if working and anyio.current_time() < end:
                    continue
                with contextlib.suppress(anyio.WouldBlock):  # came as the last task ended
                    return ws._send_rx.receive_nowait()
                raise

    message = ws.portal.call(_next)
    if message["type"] == "websocket.close":
        return Closed(message.get("code", 1000), message.get("reason") or "")
    assert message["type"] == "websocket.send", message
    return pb.Frame.FromString(message["bytes"])


def expect_frame(ws: WebSocketTestSession, body: str) -> pb.Frame:
    frame = recv(ws)
    assert isinstance(frame, pb.Frame), frame
    assert frame.WhichOneof("body") == body, frame
    return frame


def expect_refused(ws: WebSocketTestSession, reason: pb.RefusedReason, code: int) -> str:
    frame = expect_frame(ws, "refused")
    assert frame.refused.reason == reason
    closed = recv(ws)
    assert isinstance(closed, Closed) and closed.code == code, closed
    return frame.refused.detail


def connect(ws: WebSocketTestSession, **kw: Any) -> pb.Welcome:
    send(ws, hello(**kw))
    return expect_frame(ws, "welcome").welcome


def wait_until(condition: Any, timeout: float = 5.0) -> None:
    """Poll ``condition()`` from the test thread while the app's event loop runs."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.01)
