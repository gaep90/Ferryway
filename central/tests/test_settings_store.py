import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import settings_store
from ferryway_central.settings_store import SettingDef

EXAMPLE = SettingDef[list[str]]("example.hosts", list[str], [])


async def test_default_set_get_reset(session: AsyncSession) -> None:
    assert await settings_store.get(session, settings_store.AUDIT_RETENTION_DAYS) == 365
    await settings_store.set_value(session, settings_store.AUDIT_RETENTION_DAYS, 30)
    await session.commit()
    assert await settings_store.get(session, settings_store.AUDIT_RETENTION_DAYS) == 30
    await settings_store.set_value(session, settings_store.AUDIT_RETENTION_DAYS, 31)
    await session.commit()
    assert await settings_store.get(session, settings_store.AUDIT_RETENTION_DAYS) == 31
    await settings_store.reset(session, settings_store.AUDIT_RETENTION_DAYS)
    await session.commit()
    assert await settings_store.get(session, settings_store.AUDIT_RETENTION_DAYS) == 365


async def test_structured_values(session: AsyncSession) -> None:
    await settings_store.set_value(session, EXAMPLE, ["central.example.test", "192.0.2.1"])
    await session.commit()
    assert await settings_store.get(session, EXAMPLE) == ["central.example.test", "192.0.2.1"]
    assert await settings_store.all_values(session) == {
        "example.hosts": ["central.example.test", "192.0.2.1"]
    }


async def test_invalid_value(session: AsyncSession) -> None:
    with pytest.raises(settings_store.SettingValueError):
        await settings_store.set_value(session, settings_store.SETUP_COMPLETED, "maybe")  # type: ignore[arg-type]
