"""Revision 0018 on a populated database: channels and their deliveries survive, ``email`` is
accepted, and going back removes only the email channels."""

from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from ferryway_central.db import migrate
from tests.test_maintenance_migration import NOW, _id, _time

ALERT = UUID("01930000-0000-7000-8000-0000000000a1")
DELIVERY = UUID("01930000-0000-7000-8000-0000000000d1")


def _channel_id(kind: str) -> UUID:
    return UUID(int=ALERT.int + 256 + sum(kind.encode()))


async def _channel(engine: AsyncEngine, kind: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO alert_channels (id, created_at, updated_at, name, kind, enabled, "
                "language, min_severity, config, summary) VALUES "
                "(:id, :t, :t, :name, :kind, :on, 'en', 'medium', :config, '{}')"
            ),
            {
                "id": _id(_channel_id(kind), engine),
                "t": _time(NOW, engine),
                "name": f"{kind}-example",
                "kind": kind,
                "on": True,
                "config": b"sealed",
            },
        )


async def _delivery(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        values = {
            "alert": _id(ALERT, engine),
            "id": _id(DELIVERY, engine),
            "channel": _id(_channel_id("webhook"), engine),
            "t": _time(NOW, engine),
        }
        await conn.execute(
            text(
                "INSERT INTO alerts (id, created_at, event, severity, key, status, params, "
                "occurrences, last_seen_at) VALUES "
                "(:alert, :t, 'backup_failed', 'high', 'x', 'open', '{}', 1, :t)"
            ),
            {"alert": values["alert"], "t": values["t"]},
        )
        await conn.execute(
            text(
                "INSERT INTO alert_deliveries (id, created_at, alert_id, channel_id, kind, "
                "status, attempts, next_attempt_at) VALUES "
                "(:id, :t, :alert, :channel, 'open', 'sent', 1, :t)"
            ),
            values,
        )


async def _kinds(engine: AsyncEngine) -> tuple[list[str], int]:
    async with engine.connect() as conn:
        kinds = (await conn.execute(text("SELECT kind FROM alert_channels ORDER BY kind"))).all()
        deliveries = (await conn.execute(text("SELECT count(*) FROM alert_deliveries"))).scalar()
    return [k for (k,) in kinds], int(deliveries or 0)


async def test_channels_and_deliveries_survive(engine: AsyncEngine) -> None:
    await migrate.run_command(engine, "upgrade", "0017")
    await _channel(engine, "webhook")
    await _delivery(engine)
    with pytest.raises(IntegrityError):
        await _channel(engine, "email")

    await migrate.run_command(engine, "upgrade", "0018")
    assert await _kinds(engine) == (["webhook"], 1)
    await _channel(engine, "email")
    with pytest.raises(IntegrityError):
        await _channel(engine, "pigeon")

    await migrate.run_command(engine, "downgrade", "0017")
    assert await _kinds(engine) == (["webhook"], 1)
    with pytest.raises(IntegrityError):
        await _channel(engine, "email")
