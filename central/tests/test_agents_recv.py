"""The wait of the test helpers for a frame: a slow central is waited for, a lost frame is not
(STATUS.md, 23 Dec)."""

import asyncio
import logging
import time
from pathlib import Path
from uuid import UUID

import pytest

from ferryway_central.config import Settings
from ferryway_central.operations.dispatcher import Dispatcher
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests.agents import BUSY_LIMIT, agent_client, send, wait_until
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Clock,
    complete_setup,
    install_clock,
    login,
    running,
)
from tests.stage4 import connected_node, expect_operation

FIRST = 0.2
"""A limit the central cannot meet once each read takes ``SLOW`` seconds."""
SLOW = 0.8


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.mark.parametrize("lost", [False, True], ids=["slow", "lost"])
def test_a_slow_read_is_waited_for_and_a_lost_one_is_not(
    lost: bool,
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO)
    prepare = Dispatcher._prepare_read

    async def slow_prepare(self: Dispatcher, op_id: UUID) -> None:
        await asyncio.sleep(SLOW)
        if not lost:
            await prepare(self, op_id)

    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        with agent_client(client) as agent, connected_node(client, agent, c, admin) as (_, ws):
            monkeypatch.setattr(Dispatcher, "_prepare_read", slow_prepare)
            inventory = fx.default_inventory()
            del inventory.stacks[1:]
            send(ws, pb.Frame(inventory=inventory))
            wait_until(lambda: client.app.state.runtime.ops._tasks)  # type: ignore[attr-defined]
            if not lost:
                assert expect_operation(ws, FIRST).type == "definition.read"
                return
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                expect_operation(ws, FIRST)
            assert time.monotonic() - start < BUSY_LIMIT / 4
