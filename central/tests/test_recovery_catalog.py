"""Catalog document: consistent export, portable format, rebuild into an empty database
(also from an older schema revision), refusals. SQLite, or PostgreSQL with ./dev py-test-pg."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Boolean, Column, MetaData, String, Table, Uuid, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.db import migrate
from ferryway_central.db.engine import create_engine, create_session_factory
from ferryway_central.db.models import (
    Base,
    CertificateAuthority,
    DefinitionVersion,
    InstanceLease,
    Node,
    PortainerInstance,
    Setting,
    TotpCredential,
    User,
)
from ferryway_central.db.types import UTCDateTime
from ferryway_central.recovery import catalog_format, restore
from ferryway_central.recovery.catalog_format import Catalog, CatalogError
from ferryway_central.security import crypto, pki
from tests.conftest import PG_URL
from tests.recovery_fixtures import API_KEY, DEFINITION, TOTP_SECRET, keyset, populate, rows

HOLDER = UUID("01890a5d-ac96-774b-bcce-b302099a8057")
SNAPSHOT = "ab" * 32


@pytest.fixture
async def target(tmp_path: Path, database_url: str) -> AsyncIterator[AsyncEngine]:
    """A second, empty database (the new central). On PostgreSQL: a second database on the
    same server, created next to the test database."""
    if not PG_URL:
        eng = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'target.sqlite'}")
        yield eng
        await eng.dispose()
        return
    import psycopg
    from psycopg import sql

    from tests.conftest import _libpq

    url = make_url(database_url)
    name = f"{url.database}_target"
    with psycopg.connect(_libpq(PG_URL), autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    eng = create_engine(url.set(database=name).render_as_string(hide_password=False))
    try:
        yield eng
    finally:
        await eng.dispose()
        with psycopg.connect(_libpq(PG_URL), autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


async def rebuild(engine: AsyncEngine, catalog: Catalog) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(restore._rebuild, catalog, HOLDER, SNAPSHOT)


def roundtrip(catalog: Catalog) -> Catalog:
    return catalog_format.decode(catalog_format.encode(catalog))


async def table_rows(engine: AsyncEngine, name: str) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        table = Base.metadata.tables[name]
        result = await conn.execute(select(table).order_by(*table.primary_key.columns))
        return [dict(r._mapping) for r in result]


async def test_export_covers_every_model_table_except_the_excluded(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    await populate(session_factory, keyset())
    catalog = await catalog_format.read_catalog(migrated)
    names = [t.name for t in catalog.tables]
    expected = {t.name for t in Base.metadata.sorted_tables} - catalog_format.EXCLUDED_TABLES
    assert set(names) == expected
    assert catalog.schema_revision == migrate.head_revision()
    # Parents before children.
    order = [t.name for t in Base.metadata.sorted_tables]
    assert names == [n for n in order if n in expected]
    settings = catalog.table("settings")
    assert settings is not None
    keys = {row[0] for row in settings.rows}
    assert "agent.host" in keys
    assert not any(k.startswith(("setup.", "catalog.", "recovery.")) for k in keys)


def test_every_model_column_type_has_a_mapping() -> None:
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            assert catalog_format.type_name(column.type) in catalog_format.TYPES


async def test_document_is_portable_json(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    ids = await populate(session_factory, keyset())
    catalog = await catalog_format.read_catalog(migrated)
    body = json.loads(catalog_format.encode(catalog))
    assert body["format"] == "ferryway-catalog"
    assert body["format_version"] == 1
    users = next(t for t in body["tables"] if t["name"] == "users")
    columns = {c["name"]: c["type"] for c in users["columns"]}
    assert columns["id"] == "uuid" and columns["created_at"] == "datetime"
    row = dict(zip([c["name"] for c in users["columns"]], users["rows"][0], strict=True))
    assert row["id"] == str(ids["user_id"])  # canonical UUID text on both backends
    assert row["created_at"].endswith("+00:00")
    # The TOTP secret is ciphertext in the document, never the plain value.
    assert TOTP_SECRET.decode() not in catalog_format.encode(catalog).decode()
    assert DEFINITION.decode() not in catalog_format.encode(catalog).decode()


async def test_rebuild_restores_rows_and_secrets_open_with_the_master_key(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    target: AsyncEngine,
) -> None:
    ks = keyset()
    ids = await populate(session_factory, ks)
    catalog = roundtrip(await catalog_format.read_catalog(migrated))
    await rebuild(target, catalog)

    assert await migrate.current_revision(target) == migrate.head_revision()
    for table in Base.metadata.sorted_tables:
        if table.name in catalog_format.EXCLUDED_TABLES:
            continue
        before = await table_rows(migrated, table.name)
        after = await table_rows(target, table.name)
        if table.name == "settings":
            skip = ("setup.", "catalog.", "recovery.")
            before = [r for r in before if not r["key"].startswith(skip)]
            after = [r for r in after if r["key"] not in ("setup.completed", "recovery.hold")]
            for r in before + after:
                r.pop("updated_at")
        if table.name == "nodes":
            for r in before:
                r["connected"] = False
        assert after == before, table.name

    sessions = create_session_factory(target)
    totp = (await rows(sessions, TotpCredential))[0]
    assert crypto.unseal(ks.db_secrets, totp, "secret") == TOTP_SECRET
    instance = (await rows(sessions, PortainerInstance))[0]
    assert crypto.unseal(ks.db_secrets, instance, "api_key") == API_KEY
    definition = (await rows(sessions, DefinitionVersion))[0]
    assert crypto.unseal(ks.db_secrets, definition, "content") == DEFINITION
    async with sessions() as s:
        ca = await pki.load_ca(s, ks.db_secrets)
    assert ca is not None and pki.fingerprint(ca.cert) == ids["ca_fingerprint"]
    assert len(await rows(sessions, CertificateAuthority)) == 1

    # Excluded tables: only the running central's own lease.
    lease = await rows(sessions, InstanceLease)
    assert [(lease_row.holder) for lease_row in lease] == [HOLDER]
    async with target.connect() as conn:
        for name in ("sessions", "mfa_challenges", "login_states", "enrollment_tokens"):
            count = (await conn.execute(text(f"SELECT COUNT(*) FROM {name}"))).scalar_one()  # noqa: S608
            assert count == 0, name
    settings = {s.key: s.value for s in await rows(sessions, Setting)}
    assert settings["setup.completed"] is True
    # Owner decision of 11 Dec: the rebuilt central starts held (same transaction).
    assert settings["recovery.hold"] == {
        "since": settings["recovery.hold"]["since"],
        "snapshot": SNAPSHOT[:16],
        "catalog_created_at": catalog.created_at.isoformat(timespec="seconds"),
    }
    assert "setup.step" not in settings and "catalog.state" not in settings
    assert all(not n.connected for n in await rows(sessions, Node))
    user = (await rows(sessions, User))[0]
    assert user.username == "Admin-Example" and user.username_key == "admin-example"


async def test_rebuild_replaces_an_interrupted_wizard(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    target: AsyncEngine,
) -> None:
    await populate(session_factory, keyset())
    catalog = await catalog_format.read_catalog(migrated)
    await migrate.run_command(target, "upgrade", "head")
    async with create_session_factory(target)() as s:
        s.add(User(username="pending-admin", role="admin", disabled=True))
        s.add(Setting(key="setup.step", value="admin_totp"))
        await s.commit()
    await rebuild(target, catalog)
    names = [u.username for u in await rows(create_session_factory(target), User)]
    assert names == ["Admin-Example"]


async def test_failed_rebuild_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    target: AsyncEngine,
) -> None:
    await populate(session_factory, keyset())
    catalog = await catalog_format.read_catalog(migrated)
    stacks = catalog.table("stacks")
    assert stacks is not None
    broken = stacks.rows[0].copy()
    stacks.rows.append(broken)  # duplicate primary key
    await migrate.run_command(target, "upgrade", "head")
    async with create_session_factory(target)() as s:
        s.add(Setting(key="setup.step", value="admin"))
        await s.commit()
    with pytest.raises(Exception):  # noqa: B017 - the database error type depends on the backend
        await rebuild(target, catalog)
    async with create_session_factory(target)() as s:
        assert (await s.get(Setting, "setup.step")) is not None
        assert (await s.get(Setting, "recovery.hold")) is None
    assert await migrate.current_revision(target) == migrate.head_revision()


async def test_catalog_of_an_older_schema_is_upgraded(
    engine: AsyncEngine, target: AsyncEngine
) -> None:
    """Export at revision 0002 (before stage 4), restore into a central at head."""
    await migrate.run_command(engine, "upgrade", "0002")
    async with engine.connect() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    assert "stacks" not in tables
    sessions = create_session_factory(engine)
    async with sessions() as s:
        s.add(User(username="old-admin", role="admin"))
        await s.commit()
    nodes_0002 = Table(
        "nodes",
        MetaData(),
        Column("id", Uuid()),
        Column("created_at", UTCDateTime()),
        Column("name", String()),
        Column("status", String()),
        Column("connected", Boolean()),
    )
    async with engine.begin() as conn:
        await conn.execute(
            nodes_0002.insert().values(
                id=UUID(int=5),
                created_at=_now(),
                name="node-example",
                status="active",
                connected=True,
            )
        )
    catalog = roundtrip(await catalog_format.read_catalog(engine))
    assert catalog.schema_revision == "0002"
    assert "stacks" not in {t.name for t in catalog.tables}
    await rebuild(target, catalog)
    assert await migrate.current_revision(target) == migrate.head_revision()
    target_sessions = create_session_factory(target)
    assert [u.username for u in await rows(target_sessions, User)] == ["old-admin"]
    nodes = await rows(target_sessions, Node)
    assert [n.id for n in nodes] == [UUID(int=5)]
    assert nodes[0].portainer_match is None  # column added by 0003


def test_unknown_revision_is_refused() -> None:
    catalog = Catalog(
        schema_revision="s99_0042", ferryway_version="9.9.9", created_at=_now(), tables=[]
    )
    with pytest.raises(restore.RecoveryError) as err:
        restore.check_compatible(catalog)
    assert err.value.code == "catalog_too_new"
    assert restore.revision_known("0001") and restore.revision_known(migrate.head_revision() or "")


def _now() -> Any:
    from ferryway_central import clock

    return clock.utcnow()


def _doc(**changes: Any) -> bytes:
    body: dict[str, Any] = {
        "format": "ferryway-catalog",
        "format_version": 1,
        "schema_revision": "0003",
        "ferryway_version": "0.0.0",
        "created_at": "2026-12-10T10:00:00+00:00",
        "tables": [
            {
                "name": "settings",
                "columns": [{"name": "key", "type": "str"}, {"name": "value", "type": "json"}],
                "rows": [["general.language", "it"]],
            }
        ],
    }
    body.update(changes)
    return json.dumps(body).encode()


def _table(kind: str, row: list[Any]) -> dict[str, Any]:
    return {"name": "t", "columns": [{"name": "a", "type": kind}], "rows": [row]}


def test_decode_accepts_a_valid_document() -> None:
    catalog = catalog_format.decode(_doc())
    assert catalog.counts() == {"settings": 1}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"format": "other"}, "catalog_invalid"),
        ({"format_version": 2}, "catalog_too_new"),
        ({"format_version": "1"}, "catalog_invalid"),
        ({"schema_revision": ""}, "catalog_invalid"),
        ({"created_at": "2026-12-10T10:00:00"}, "catalog_invalid"),
        ({"tables": [{"name": "Bad Name", "columns": [], "rows": []}]}, "catalog_invalid"),
        (
            {"tables": [{"name": "t", "columns": [{"name": "a", "type": "decimal"}], "rows": []}]},
            "catalog_invalid",
        ),
        (
            {"tables": [_table("int", [1, 2])]},
            "catalog_invalid",
        ),
        (
            {"tables": [_table("uuid", ["x"])]},
            "catalog_invalid",
        ),
        (
            {"tables": [_table("int", [True])]},
            "catalog_invalid",
        ),
    ],
)
def test_decode_refuses_bad_documents(changes: dict[str, Any], code: str) -> None:
    with pytest.raises(CatalogError) as err:
        catalog_format.decode(_doc(**changes))
    assert err.value.code == code
    assert "general.language" not in str(err.value)


def test_decode_refuses_non_json() -> None:
    with pytest.raises(CatalogError):
        catalog_format.decode(b"\xff not json")


async def test_table_without_a_model_stops_the_export(migrated: AsyncEngine) -> None:
    async with migrated.begin() as conn:
        await conn.execute(text("CREATE TABLE stray_table (id INTEGER PRIMARY KEY)"))
    with pytest.raises(CatalogError) as err:
        await catalog_format.read_catalog(migrated)
    assert err.value.code == "catalog_unknown_table"


async def test_catalog_with_a_table_unknown_at_its_revision_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    target: AsyncEngine,
) -> None:
    await populate(session_factory, keyset())
    catalog = await catalog_format.read_catalog(migrated)
    catalog.schema_revision = "0002"  # stage 4 tables do not exist at 0002
    with pytest.raises(CatalogError):
        await rebuild(target, catalog)
    assert await migrate.current_revision(target) is None


async def test_digest_ignores_the_date_only(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    ks = keyset()
    await populate(session_factory, ks)
    first = await catalog_format.read_catalog(migrated)
    second = await catalog_format.read_catalog(migrated)
    second.created_at = first.created_at.replace(year=2030)
    assert catalog_format.content_digest(first, ks.catalog) == catalog_format.content_digest(
        second, ks.catalog
    )
    async with session_factory() as s:
        s.add(Setting(key="general.timezone", value="Europe/Rome"))
        await s.commit()
    third = await catalog_format.read_catalog(migrated)
    assert catalog_format.content_digest(third, ks.catalog) != catalog_format.content_digest(
        first, ks.catalog
    )
    # Writing this installation's own copy state does not change the catalog.
    async with session_factory() as s:
        await s.merge(Setting(key="catalog.state", value={"last_attempt_at": "x"}))
        await s.commit()
    fourth = await catalog_format.read_catalog(migrated)
    assert catalog_format.content_digest(fourth, ks.catalog) == catalog_format.content_digest(
        third, ks.catalog
    )


def test_only_exact_revision_ids_are_known() -> None:
    assert restore.revision_known("0003")
    for value in ("head", "heads", "base", "000", "", "0003@head"):
        assert not restore.revision_known(value), value


async def test_sql_null_json_stays_sql_null(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    target: AsyncEngine,
) -> None:
    """A nullable JSON column keeps SQL NULL (``IS NULL``) after the restore; a JSON ``null``
    in a NOT NULL JSON column (settings.value) still loads."""
    from ferryway_central.db.models import AuditEntry

    async with session_factory() as s:
        s.add(AuditEntry(actor="system", action="test.without_detail", outcome="success"))
        s.add(Setting(key="example.none", value=None))
        await s.commit()
    query = "SELECT COUNT(*) FROM audit_entries WHERE detail IS NULL"
    async with migrated.connect() as conn:
        before = (await conn.execute(text(query))).scalar_one()
    assert before >= 1
    await rebuild(target, roundtrip(await catalog_format.read_catalog(migrated)))
    async with target.connect() as conn:
        after = (await conn.execute(text(query))).scalar_one()
        loaded = (
            await conn.execute(
                text(
                    "SELECT COUNT(*) FROM settings WHERE key = 'example.none' AND value IS NOT NULL"
                )
            )
        ).scalar_one()
    assert after == before
    assert loaded == 1  # JSON null in a NOT NULL column


@pytest.mark.skipif(bool(PG_URL), reason="SQLite locking")
async def test_sqlite_export_reads_a_snapshot_without_the_write_lock(
    migrated: AsyncEngine,
) -> None:
    """The export transaction (deferred BEGIN, WAL) does not block a writer and does not see
    what the writer commits meanwhile."""
    from ferryway_central.db.engine import SQLITE_READ_ONLY

    count = "SELECT COUNT(*) FROM settings"
    async with migrated.connect() as reader:
        reader = await reader.execution_options(**{SQLITE_READ_ONLY: True})
        async with reader.begin():
            first = (await reader.execute(text(count))).scalar_one()
            # With the write lock held by the reader this would wait 5 s and fail.
            writer_engine = create_engine(migrated.url.render_as_string(hide_password=False))
            try:
                async with writer_engine.connect() as writer, writer.begin():
                    await writer.execute(
                        text(
                            "INSERT INTO settings (key, value, updated_at) "
                            "VALUES ('example.writer', '1', '2026-12-10 10:00:00')"
                        )
                    )
            finally:
                await writer_engine.dispose()
            assert (await reader.execute(text(count))).scalar_one() == first
    async with migrated.connect() as conn:
        assert (await conn.execute(text(count))).scalar_one() == first + 1
