"""Nodes outside the network: the public address, who answers there, the address each node gets,
what a node may send."""

import asyncio
import ssl
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from cryptography import x509
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central.db.models import Node
from ferryway_central.nodes import address
from ferryway_central.security import pki
from tests.agents import create_enrollment, enroll, new_csr
from tests.helpers import Admin, Clock
from tests.test_nodes import c, env, node_json, rows  # noqa: F401

Env = tuple[TestClient, TestClient, Admin]
URL = "/api/v1/settings/nodes/public-address"


def checked(monkeypatch: pytest.MonkeyPatch, answer: str = "ok") -> None:
    async def fake(host: str, port: int, ca: pki.CaMaterial) -> str:
        return answer

    monkeypatch.setattr(address, "check", fake)


def test_each_node_gets_its_address(
    env: Env,  # noqa: F811
    c: Clock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, agent, admin = env
    checked(monkeypatch, "unreachable")
    r = client.post("/api/v1/nodes/enrollment", json={"name": "far-example", "remote": True})
    assert r.status_code == 409 and r.json()["code"] == "public_address_missing"
    assert client.put(URL, json={"host": "not a host"}).status_code == 422
    # Saved also when it does not answer: a router may refuse it from inside.
    r = client.put(URL, json={"host": "Agents.Example.Test"})
    assert r.json() == {"host": "agents.example.test", "port": 443, "check": "unreachable"}
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    server = x509.load_pem_x509_certificate(
        (Path(runtime.settings.agent_endpoint_dir) / "server.pem").read_bytes()
    )
    names = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == [
        "central.example.test",
        "agents.example.test",
    ]
    r = client.post("/api/v1/nodes/enrollment", json={"name": "far-example", "remote": True})
    assert r.status_code == 201, r.text
    assert r.json()["agent_url"] == "https://agents.example.test:443"
    # The command given out holds this address: it stays until the command expires.
    r2 = client.put(URL, json={"host": "other.example.test"})
    assert (r2.status_code, r2.json()["code"]) == (409, "public_address_in_use")
    assert enroll(agent, r.json()["token"], new_csr()[1]).status_code == 200
    near = create_enrollment(client, c, admin, "near-example")
    assert near["agent_url"] == "https://central.example.test:8443"
    assert enroll(agent, near["token"], new_csr()[1]).status_code == 200
    ids = {n.name: n.id for n in rows(client, select(Node))}
    assert node_json(client, str(ids["far-example"]))["remote"] is True
    assert node_json(client, str(ids["near-example"]))["remote"] is False

    destination, repository = uuid4(), uuid4()

    async def url(node_id: UUID | None) -> str:
        async with runtime.session_factory() as db:
            return await address.repository_url(db, node_id, destination, repository)

    assert client.portal is not None
    path = f"/repo/{destination}/{repository}/"
    assert client.portal.call(url, ids["far-example"]) == f"https://agents.example.test{path}"
    assert (
        client.portal.call(url, ids["near-example"]) == f"https://central.example.test:8443{path}"
    )
    # Its agents keep the address: another one is refused, the same one is checked again.
    r = client.put(URL, json={"host": "other.example.test"})
    assert r.status_code == 409 and r.json()["code"] == "public_address_in_use"
    checked(monkeypatch)
    assert client.put(URL, json={"host": "agents.example.test"}).json()["check"] == "ok"


def test_upload_limit(env: Env, c: Clock) -> None:  # noqa: F811
    client, agent, admin = env
    token = create_enrollment(client, c, admin, "node-example")["token"]
    assert enroll(agent, token, new_csr()[1]).status_code == 200
    node_id = rows(client, select(Node))[0].id
    url = f"/api/v1/nodes/{node_id}/upload-limit"
    assert client.put(url, json={"megabits": 0}).status_code == 422

    async def kib() -> int:
        async with client.app.state.runtime.session_factory() as db:  # type: ignore[attr-defined]
            return await address.upload_limit_kib(db, node_id)

    assert client.portal is not None
    assert client.portal.call(kib) == 0
    assert client.put(url, json={"megabits": 10}).json()["upload_limit_mbit"] == 10
    assert client.portal.call(kib) == 1220
    assert client.put(url, json={"megabits": None}).json()["upload_limit_mbit"] is None


async def test_who_answers(tmp_path: Path) -> None:
    ca, other = pki.create_ca(), pki.create_ca()

    async def serve(issuer: pki.CaMaterial) -> Any:
        issued = pki.issue_server_cert(issuer, ["127.0.0.1"])
        assert issued.key_pem is not None
        cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
        cert.write_text(issued.cert_pem)
        key.write_bytes(issued.key_pem)
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(cert, key)
        return await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0, ssl=context)

    for issuer, answer in ((ca, "ok"), (other, "other_certificate")):
        server = await serve(issuer)
        port = server.sockets[0].getsockname()[1]
        assert await address.check("127.0.0.1", port, ca) == answer
        server.close()
    assert await address.check("127.0.0.1", port, ca) == "unreachable"
