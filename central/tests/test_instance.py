import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.db.models import InstanceLease
from ferryway_central.instance import InstanceAlreadyRunningError, Lease


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2030, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


async def test_single_instance(session_factory: async_sessionmaker[AsyncSession]) -> None:
    clock = Clock()
    first = Lease(session_factory, clock=clock)
    second = Lease(session_factory, clock=clock)
    await first.acquire()
    await first.acquire()  # idempotent for the holder
    with pytest.raises(InstanceAlreadyRunningError):
        await second.acquire()
    clock.now += timedelta(seconds=29)
    assert await first.heartbeat()
    clock.now += timedelta(seconds=29)
    with pytest.raises(InstanceAlreadyRunningError):
        await second.acquire()


async def test_stale_lease_taken_over(session_factory: async_sessionmaker[AsyncSession]) -> None:
    clock = Clock()
    first = Lease(session_factory, clock=clock)
    second = Lease(session_factory, clock=clock)
    await first.acquire()
    clock.now += timedelta(seconds=31)
    await second.acquire()
    assert not await first.heartbeat()
    assert await second.heartbeat()
    await first.release()  # not the holder: no effect
    async with session_factory() as s:
        row = await s.get(InstanceLease, 1)
        assert row is not None and row.holder == second.holder


async def test_release(session_factory: async_sessionmaker[AsyncSession]) -> None:
    first = Lease(session_factory)
    await first.acquire()
    await first.release()
    await Lease(session_factory).acquire()


async def test_keep_alive_reports_loss(session_factory: async_sessionmaker[AsyncSession]) -> None:
    clock = Clock()
    first = Lease(session_factory, clock=clock)
    await first.acquire()
    lost = asyncio.Event()
    task = asyncio.create_task(first.keep_alive(lost.set, every=timedelta(milliseconds=5)))
    await asyncio.sleep(0.05)
    assert not lost.is_set()
    later = Clock()
    later.now = clock.now + timedelta(minutes=5)  # first holder's heartbeats look stale
    await Lease(session_factory, clock=later).acquire()
    await asyncio.wait_for(lost.wait(), timeout=5)
    await asyncio.wait_for(task, timeout=5)
