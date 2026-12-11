"""Leak test for stage 4: planted invented secrets in ``.env``, an ``env_file``, an inline
``environment`` value, a ``--password=`` argument, a CIFS volume option, a Portainer ``Env``
value and the Portainer API key must not appear in the masked view or diff, in the logs, the
audit log, any API response (except reveal and download) or, in clear, in the SQLite file."""

import asyncio
import logging
from pathlib import Path

import httpx2 as httpx
import pytest
from sqlalchemy import select

from ferryway_central.config import Settings
from ferryway_central.db.engine import create_engine
from ferryway_central.db.models import Base
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests import secrets_fixtures as sx
from tests.agents import agent_client, send, wait_until
from tests.fake_portainer import GIT_2_39, FakePortainer, stack_record
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    complete_setup,
    install_clock,
    login,
    running,
    settle,
    step_up,
)
from tests.stage4 import answer_reads, compose_result, connected_node, container_result

CLEAR_ALLOWED = ("/reveal", "/download")
DEFINITION_SECRETS = (*sx.ALL, sx.PORTAINER_ENV_SECRET)


async def _dump(url: str) -> list[str]:
    engine = create_engine(url)
    out: list[str] = []
    try:
        async with engine.connect() as conn:
            for table in Base.metadata.sorted_tables:
                for row in await conn.execute(select(table)):
                    out.extend(v.decode("latin-1") if isinstance(v, bytes) else str(v) for v in row)
    finally:
        await engine.dispose()
    return out


def test_no_definition_or_portainer_secret_leaks(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)
    c = install_clock(monkeypatch)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    fake = FakePortainer.with_node()
    fake.stacks = [stack_record(7, "portainer-app", 2, git=GIT_2_39)]
    fake.files = {7: sx.COMPOSE}
    responses: list[tuple[str, str]] = []

    def record(response: httpx.Response) -> None:
        response.read()
        headers = "\n".join(f"{k}: {v}" for k, v in response.headers.items())
        body = response.content.decode("latin-1")
        responses.append((response.request.url.path, headers + "\n" + body))

    with running(settings, caplog) as (client, code):
        client.app.state.runtime.portainer.transport = fake.transport  # type: ignore[attr-defined]
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        client.event_hooks["response"] = [record]
        r = client.post(
            "/api/v1/portainer-instances",
            json={
                "name": "portainer-example",
                "url": "https://portainer.example.test",
                "api_key": sx.PORTAINER_KEY,
            },
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 201
        settle(client)
        with agent_client(client) as agent, connected_node(client, agent, c, admin) as (_node, ws):
            client.portal.call(client.app.state.runtime.portainer.sync_all)  # type: ignore[attr-defined,union-attr]
            inv = fx.default_inventory()
            portainer_app = fx.container(
                "portainer-app-1",
                "9" * 64,
                project="portainer-app",
                service="app",
                working_dir="/data/compose/7",
            )
            inv.stacks.append(fx.compose_stack("portainer-app", portainer_app))
            send(ws, pb.Frame(inventory=inv))
            answer_reads(
                ws,
                {
                    "compose:example": compose_result(),
                    "container:tool-example": container_result(),
                    "compose:portainer-app": compose_result("compose:portainer-app", files=False),
                },
            )
            wait_until(
                lambda: all(s["definition_read_at"] for s in client.get("/api/v1/stacks").json())
            )
            stacks = {s["key"]: s for s in client.get("/api/v1/stacks").json()}
            changed = sx.DOTENV.replace(sx.DOTENV_SECRET, sx.DOTENV_SECRET + "-2")
            sid = stacks["compose:example"]["id"]
            client.post(f"/api/v1/stacks/{sid}/definition/read")
            answer_reads(
                ws,
                {
                    "compose:example": compose_result(
                        dotenv=changed, drift=pb.DEFINITION_DRIFT_NEWER
                    )
                },
            )
            wait_until(lambda: len(client.get(f"/api/v1/stacks/{sid}/definitions").json()) == 2)
            for stack in stacks.values():
                client.get(f"/api/v1/stacks/{stack['id']}")
                for v in client.get(f"/api/v1/stacks/{stack['id']}/definitions").json():
                    client.get(f"/api/v1/stacks/{stack['id']}/definitions/{v['version']}")
            client.get(f"/api/v1/stacks/{sid}/definitions/2/diff", params={"against": 1})
            r = client.post(
                f"/api/v1/stacks/{sid}/definitions/1/reveal", headers=step_up(c, admin.secret)
            )
            assert r.status_code == 200 and sx.DOTENV_SECRET in r.text
            r = client.post(
                f"/api/v1/stacks/{sid}/definitions/1/download", headers=step_up(c, admin.secret)
            )
            assert r.status_code == 200
            pid = stacks["compose:portainer-app"]["id"]
            r = client.post(
                f"/api/v1/stacks/{pid}/definitions/1/reveal", headers=step_up(c, admin.secret)
            )
            assert sx.PORTAINER_ENV_SECRET in r.text  # the Portainer part was read
            assert "git.example.test/team/app.git" in r.text
            client.get("/api/v1/portainer-instances")
            client.get(
                f"/api/v1/portainer-instances/{client.get('/api/v1/portainer-instances').json()[0]['id']}/environments"
            )
            client.get("/api/v1/nodes")
            client.get("/api/v1/audit", params={"limit": 500})
            client.get("/api/v1/audit/export", params={"format": "json"})

    assert len(responses) > 20
    # Credentials in a git URL (Portainer 2.39.9, K10) are cut before anything stores them:
    # not even the clear view or the download has them.
    assert [path for path, text in responses if sx.GIT_SECRET in text] == []
    for path, text in responses:
        leaked = [s for s in DEFINITION_SECRETS if s in text]
        if path.endswith(CLEAR_ALLOWED):
            continue
        assert leaked == [], path
        assert sx.PORTAINER_KEY not in text, path
    log_text = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    everything = (*DEFINITION_SECRETS, sx.PORTAINER_KEY, sx.GIT_SECRET)
    assert [s for s in everything if s in log_text] == []
    stored = asyncio.run(_dump(database_url))
    assert [s for s in everything if any(s in v for v in stored)] == []
    if database_url.startswith("sqlite"):
        raw = b"".join(p.read_bytes() for p in (tmp_path / "data").rglob("*.sqlite*"))
        raw += b"".join(p.read_bytes() for p in tmp_path.glob("test.sqlite*"))
        assert [s for s in everything if s.encode() in raw] == []
