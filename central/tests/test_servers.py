"""The two listening ports with real uvicorn servers: the public app and the agent endpoints."""

import asyncio
import socket
from pathlib import Path

import httpx2 as httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from ferryway_central.__main__ import build_servers, serve
from ferryway_central.agent_api import HEADER_PROXY_AUTH
from ferryway_central.config import Settings


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


async def test_two_ports(tmp_path: Path, database_url: str) -> None:
    public, internal = _free_port(), _free_port()
    settings = Settings(
        data_dir=tmp_path / "data",
        database_url=database_url,
        listen_host="127.0.0.1",
        listen_port=public,
        agent_listen_host="127.0.0.1",
        agent_listen_port=internal,
    )
    main, agent = build_servers(settings)
    task = asyncio.create_task(serve(main, agent))
    try:
        async with asyncio.timeout(20):
            while not agent.started:
                assert not task.done(), task
                await asyncio.sleep(0.05)
        secret = (settings.agent_endpoint_dir / "proxy.secret").read_text()
        proxy = {HEADER_PROXY_AUTH: secret}
        async with httpx.AsyncClient() as http:
            assert (await http.get(f"http://127.0.0.1:{public}/healthz")).status_code == 200
            # The internal port answers only requests carrying the internal proxy's secret.
            assert (await http.get(f"http://127.0.0.1:{internal}/healthz")).status_code == 403
            r = await http.get(
                f"http://127.0.0.1:{internal}/healthz", headers={HEADER_PROXY_AUTH: "x" * 43}
            )
            assert r.status_code == 403
            r = await http.get(f"http://127.0.0.1:{internal}/healthz", headers=proxy)
            assert r.status_code == 200
            # Agent endpoints only on the internal port, the API only on the public one.
            headers = {"X-Ferryway-Client-Verified": "1"}
            r = await http.post(f"http://127.0.0.1:{public}/agent/v1/enroll", headers=headers)
            assert r.status_code == 404
            r = await http.get(f"http://127.0.0.1:{internal}/api/v1/version", headers=proxy)
            assert r.status_code == 404
            # Setup not completed: enrolment is not available yet.
            url = f"http://127.0.0.1:{internal}/agent/v1/enroll"
            assert (await http.post(url, json={}, headers=proxy)).status_code == 503
            forged = {"X-Ferryway-Client-Verified": "1", "X-Ferryway-Client-Ip": "192.0.2.9"}
            assert (await http.post(url, json={}, headers=forged)).status_code == 403
        # WebSocket support on the internal port: without the secret the handshake is refused.
        ws_url = f"ws://127.0.0.1:{internal}/agent/v1/channel"
        with pytest.raises(InvalidStatus) as refused:
            async with connect(ws_url, additional_headers={"X-Ferryway-Client-Verified": "1"}):
                pass
        assert refused.value.response.status_code == 403
        # With it: refused too while setup is not completed (closed with "try again later").
        with pytest.raises(InvalidStatus) as refused:
            async with connect(ws_url, additional_headers=proxy):
                pass
        assert refused.value.response.status_code == 403
    finally:
        main.should_exit = True
        async with asyncio.timeout(20):
            await task
    assert agent.should_exit
