"""Background loops end between runs; a late one is cancelled once and waited for."""

import asyncio
from datetime import timedelta

from ferryway_central import loops


async def test_a_late_loop_is_cancelled_and_waited_for() -> None:
    stop = asyncio.Event()
    cleaned = asyncio.Event()

    async def stubborn() -> None:
        try:
            await asyncio.sleep(3600)  # never reaches a pause
        finally:
            await asyncio.sleep(0.05)  # cleanup after the cancel (a connection closed)
            cleaned.set()

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    await loops.stop_task(stop, task, timeout=0.05)
    assert task.done() and cleaned.is_set()


async def test_a_loop_ends_at_its_pause() -> None:
    stop = asyncio.Event()
    runs = 0

    async def loop() -> None:
        nonlocal runs
        while True:
            runs += 1
            if await loops.pause(stop, timedelta(seconds=3600)):
                return

    task = asyncio.create_task(loop())
    await asyncio.sleep(0)
    await loops.stop_task(stop, task, timeout=5)
    assert task.done() and not task.cancelled() and runs == 1
