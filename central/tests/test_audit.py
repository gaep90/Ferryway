import csv
import io
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import audit
from ferryway_central.db.models import Outcome

T0 = datetime(2030, 1, 1, tzinfo=UTC)


async def _seed(session: AsyncSession) -> uuid.UUID:
    admin = uuid.uuid4()
    await audit.record(session, action="setup.finish", at=T0)
    await audit.record(
        session,
        action="user.create",
        actor=admin,
        actor_name="admin-example",
        target="user:observer-example",
        ip="192.0.2.7",
        detail={"role": "observer"},
        at=T0 + timedelta(minutes=1),
    )
    await audit.record(
        session,
        action="auth.login",
        outcome=Outcome.FAILURE,
        actor_name="=cmd|' /C calc'!A0",
        ip="198.51.100.4",
        at=T0 + timedelta(minutes=2),
    )
    await session.commit()
    return admin


async def test_record_and_query(session: AsyncSession) -> None:
    admin = await _seed(session)
    rows, total = await audit.query(session)
    assert total == 3
    assert [r.action for r in rows] == ["auth.login", "user.create", "setup.finish"]
    assert rows[2].actor == audit.SYSTEM
    rows, total = await audit.query(session, audit.AuditFilter(actor=str(admin)))
    assert total == 1 and rows[0].detail == {"role": "observer"}
    rows, total = await audit.query(session, audit.AuditFilter(outcome=Outcome.FAILURE))
    assert [r.action for r in rows] == ["auth.login"]
    window = audit.AuditFilter(since=T0 + timedelta(seconds=30), until=T0 + timedelta(minutes=2))
    rows, total = await audit.query(session, window)
    assert [r.action for r in rows] == ["user.create"]
    rows, total = await audit.query(session, limit=1, offset=1)
    assert total == 3 and [r.action for r in rows] == ["user.create"]


@pytest.mark.parametrize(
    "detail",
    [
        {"password": "x"},
        {"new_password_hash": "x"},
        {"TOTP_code": "x"},
        {"otpauth": "x"},
        {"nested": {"recovery_codes": ["x"]}},
        {"session_token": "x"},
        {"master_key": "x"},
    ],
)
async def test_rejects_secret_like_detail(session: AsyncSession, detail: dict[str, object]) -> None:
    with pytest.raises(audit.AuditDetailError):
        await audit.record(session, action="user.update", detail=detail)


async def test_invalid_outcome(session: AsyncSession) -> None:
    with pytest.raises(ValueError):
        await audit.record(session, action="x.y", outcome="maybe")


async def test_exports(session: AsyncSession) -> None:
    await _seed(session)
    text = await audit.export_csv(session)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [r["action"] for r in rows] == ["auth.login", "user.create", "setup.finish"]
    assert rows[0]["actor_name"].startswith("'=")  # formula neutralised
    assert json.loads(rows[1]["detail"]) == {"role": "observer"}
    data = json.loads(await audit.export_json(session, audit.AuditFilter(action="user.create")))
    assert len(data) == 1 and data[0]["ip"] == "192.0.2.7"
    assert datetime.fromisoformat(data[0]["at"]) == T0 + timedelta(minutes=1)


async def test_purge(session: AsyncSession) -> None:
    await _seed(session)
    assert await audit.purge_older_than(session, T0 + timedelta(seconds=90)) == 2
    await session.commit()
    assert (await audit.query(session))[1] == 1
