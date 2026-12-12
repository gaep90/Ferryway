"""Migrations, model/migration parity, SQLite connection setup, backup, model behaviour."""

import logging
import sqlite3
import stat
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import delete, func, inspect, select
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.db import migrate
from ferryway_central.db.backup import backup_sqlite
from ferryway_central.db.models import (
    AuditEntry,
    Base,
    PasswordCredential,
    Role,
    TotpCredential,
    User,
)
from ferryway_central.ids import uuid7

ALL_TABLES = set(Base.metadata.tables)


async def _tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return set(await conn.run_sync(lambda c: inspect(c).get_table_names()))


async def test_upgrade_downgrade_upgrade(engine: AsyncEngine) -> None:
    await migrate.run_command(engine, "upgrade", "head")
    assert await _tables(engine) == ALL_TABLES | {"alembic_version"}
    assert await migrate.current_revision(engine) == migrate.head_revision()
    await migrate.run_command(engine, "downgrade", "base")
    assert await _tables(engine) == {"alembic_version"}
    assert await migrate.current_revision(engine) is None
    await migrate.run_command(engine, "upgrade", "head")
    assert await _tables(engine) == ALL_TABLES | {"alembic_version"}


def _diff(conn: Connection) -> list[object]:
    ctx = MigrationContext.configure(conn, opts={"compare_type": True})
    return list(compare_metadata(ctx, Base.metadata))


async def test_models_match_migrations(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        assert await conn.run_sync(_diff) != []  # the comparison does detect differences
    await migrate.run_command(engine, "upgrade", "head")
    async with engine.connect() as conn:
        assert await conn.run_sync(_diff) == []


async def test_one_copy_per_snapshot_and_repository(engine: AsyncEngine) -> None:
    """Revision 0008: the database refuses a second copy of one data snapshot in a repository
    (stage 6 checks it first under the repository lock)."""
    await migrate.run_command(engine, "upgrade", "head")
    async with engine.connect() as conn:
        indexes = await conn.run_sync(lambda c: inspect(c).get_indexes("backup_copies"))
    found = [i for i in indexes if i["name"] == "uq_backup_copies_repository_snapshot"]
    assert len(found) == 1
    assert found[0]["unique"] and found[0]["column_names"] == ["repository_id", "data_snapshot_id"]
    await migrate.run_command(engine, "downgrade", "0007")
    async with engine.connect() as conn:
        indexes = await conn.run_sync(lambda c: inspect(c).get_indexes("backup_copies"))
    assert "uq_backup_copies_repository_snapshot" not in {i["name"] for i in indexes}


async def test_upgrade_to_head_fresh_db_no_backup(engine: AsyncEngine, tmp_path: Path) -> None:
    assert await migrate.upgrade_to_head(engine, tmp_path / "backups") is None
    assert await migrate.upgrade_to_head(engine, tmp_path / "backups") is None
    assert await migrate.current_revision(engine) == migrate.head_revision()


async def test_upgrade_to_head_copies_existing_sqlite(engine: AsyncEngine, tmp_path: Path) -> None:
    await migrate.run_command(engine, "upgrade", "head")
    await migrate.run_command(engine, "downgrade", "base")  # schema behind head, file exists
    copy = await migrate.upgrade_to_head(engine, tmp_path / "backups")
    if engine.dialect.name != "sqlite":
        assert copy is None
        return
    assert copy is not None and copy.exists()
    assert "unversioned" in copy.name
    assert await migrate.current_revision(engine) == migrate.head_revision()


def test_backup_sqlite(tmp_path: Path) -> None:
    src = tmp_path / "db.sqlite"
    with sqlite3.connect(src) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('example')")
    conn.close()
    copy = backup_sqlite(src, tmp_path / "backups", "0001")
    assert copy.parent == tmp_path / "backups"
    assert copy.name.startswith("ferryway-") and copy.name.endswith("-0001.sqlite")
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    check = sqlite3.connect(copy)
    try:
        assert check.execute("SELECT v FROM t").fetchall() == [("example",)]
    finally:
        check.close()


async def test_sqlite_pragmas(migrated: AsyncEngine) -> None:
    if migrated.dialect.name != "sqlite":
        pytest.skip("SQLite only")
    async with migrated.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar() == "wal"
        assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1
        assert (await conn.exec_driver_sql("PRAGMA secure_delete")).scalar() == 1


async def test_user_identity_and_case_insensitive_username(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory.begin() as s:
        user = User(username="Admin-Example", role=Role.ADMIN)
        s.add(user)
    assert user.id.version == 7
    assert user.username_key == "admin-example"
    assert user.language == "en" and user.disabled is False
    with pytest.raises(IntegrityError):
        async with session_factory.begin() as s:
            s.add(User(username="ADMIN-example", role=Role.OBSERVER))
    async with session_factory() as s:
        key = User.key_for("ADMIN-EXAMPLE")
        found = await s.scalar(select(User).where(User.username_key == key))
        assert found is not None and found.id == user.id


async def test_check_constraint(session_factory: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(IntegrityError):
        async with session_factory.begin() as s:
            s.add(User(username="observer-example", role="root"))


async def test_datetimes_are_aware_utc(session_factory: async_sessionmaker[AsyncSession]) -> None:
    plus2 = timezone(timedelta(hours=2))
    created = datetime(2030, 5, 1, 12, 0, 0, 123456, tzinfo=plus2)
    async with session_factory.begin() as s:
        user = User(username="tz-example", role=Role.OBSERVER, created_at=created)
        s.add(user)
    async with session_factory() as s:
        loaded = await s.get(User, user.id)
        assert loaded is not None
        assert loaded.created_at.tzinfo == UTC
        assert loaded.created_at == created
        assert loaded.created_at.hour == 10
    with pytest.raises(StatementError):
        async with session_factory.begin() as s:
            naive = datetime(2030, 1, 1)
            s.add(User(username="naive-example", role=Role.OBSERVER, created_at=naive))


async def test_cascade_delete(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory.begin() as s:
        user = User(username="cascade-example", role=Role.OBSERVER)
        s.add(user)
        await s.flush()
        s.add(PasswordCredential(user_id=user.id, hash="$argon2id$fake"))
        s.add(TotpCredential(user_id=user.id, secret=b"\x01fake"))
    async with session_factory.begin() as s:
        await s.execute(delete(User.__table__).where(User.__table__.c.id == user.id))
    async with session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(PasswordCredential)) == 0
        assert await s.scalar(select(func.count()).select_from(TotpCredential)) == 0


async def test_audit_entries_cannot_be_updated(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory.begin() as s:
        entry = AuditEntry(actor="system", action="test.example", outcome="success")
        s.add(entry)
    with pytest.raises(RuntimeError, match="append-only"):
        async with session_factory.begin() as s:
            loaded = await s.get(AuditEntry, entry.id)
            assert loaded is not None
            loaded.action = "tampered"


def test_explicit_id_wins() -> None:
    fixed = uuid.UUID(int=5)
    assert User(id=fixed, username="x", role="admin").id == fixed


def test_database_url_helper(database_url: str) -> None:
    assert make_url(database_url).get_backend_name() in {"sqlite", "postgresql"}


async def test_statement_parameters_never_in_errors(
    session_factory: async_sessionmaker[AsyncSession], caplog: pytest.LogCaptureFixture
) -> None:
    secret_hash = "$argon2id$v=19$m=8,t=1,p=1$test-only-fake-hash-value"  # noqa: S105 - fake
    async with session_factory() as s:
        s.add(PasswordCredential(user_id=uuid7(), hash=secret_hash))  # no such user
        with pytest.raises(IntegrityError) as err:
            await s.flush()
    logging.getLogger("test").exception("database error", exc_info=err.value)
    assert secret_hash not in str(err.value) and secret_hash not in repr(err.value)
    assert secret_hash not in caplog.text
    assert "hidden" in str(err.value)
