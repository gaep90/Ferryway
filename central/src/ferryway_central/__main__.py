"""Entry point: run the central with uvicorn on two ports.

- ``listen_port`` (8080): web interface and ``/api/v1``, behind the user's reverse proxy.
- ``agent_listen_port`` (8081): agent endpoints, reached only by the internal proxy (Caddy).

Both servers run in one event loop and share the runtime built by the main application's
lifespan. The agent server starts once the main one is up, and stops when it stops; signals
are handled by the main server only.
"""

import asyncio
import contextlib
import gc
from collections.abc import Iterator

import uvicorn
from fastapi import FastAPI

from ferryway_central.app import create_app
from ferryway_central.channel.protocol import MAX_FRAME_BYTES
from ferryway_central.config import Settings
from ferryway_central.schedule.times import known_zones


class _AgentServer(uvicorn.Server):
    """Leaves signal handling to the main server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def build_servers(settings: Settings) -> tuple[uvicorn.Server, uvicorn.Server]:
    """The main server (8080, owns the lifespan and the signals) and the agent server (8081)."""
    app = create_app(settings)
    main = uvicorn.Server(
        uvicorn.Config(
            app,
            host=settings.listen_host,
            port=settings.listen_port,
            proxy_headers=False,  # the app applies FERRYWAY_TRUSTED_PROXIES itself
            ws="none",
        )
    )
    agent = _AgentServer(
        uvicorn.Config(
            app.state.agent_app,
            host=settings.agent_listen_host,
            port=settings.agent_listen_port,
            proxy_headers=False,  # identity comes from the internal proxy's own headers
            lifespan="off",
            # Named, not "auto": this protocol reads at most one message ahead of the app (it
            # pauses the transport after each message until the app receives it; uvicorn 0.56.0
            # websockets_sansio_impl.py), so ws_max_queue does not apply. Connection limits are
            # enforced by the channel handler (ChannelHub.admit): uvicorn's limit_concurrency
            # does not cover WebSocket upgrades.
            ws="websockets-sansio",
            ws_max_size=MAX_FRAME_BYTES,
        )
    )

    return main, agent


async def serve(main: uvicorn.Server, agent: uvicorn.Server) -> None:
    """Run both servers until the main one stops (signal, or ``main.should_exit``)."""

    async def run_agent() -> None:
        while not main.started:
            if main.should_exit:
                return
            await asyncio.sleep(0.1)
        task = asyncio.create_task(agent.serve())
        while not main.should_exit and not task.done():
            await asyncio.sleep(0.2)
        agent.should_exit = True
        await task

    await asyncio.gather(main.serve(), run_agent())


def prepare(app: FastAPI) -> None:
    """Do before serving what would otherwise stop the event loop while it serves.

    FastAPI resolves the included routes at the first request that reaches them (about 0.3 s
    of CPU for the whole API): one match of an unknown path does it here. The time zone names
    are read from about 500 files at their first use. The modules and the
    routes, about 260,000 objects, live as long as the process: frozen, they are skipped by
    the full garbage collections (about 0.3 s each otherwise)."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/",
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }
    for route in app.router.routes:
        route.matches(dict(scope))
    known_zones()
    gc.collect()
    gc.freeze()


def main() -> None:
    servers = build_servers(Settings())
    app = servers[0].config.app
    assert isinstance(app, FastAPI)
    prepare(app)
    asyncio.run(serve(*servers))


if __name__ == "__main__":
    main()
