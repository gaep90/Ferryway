"""The catalog document: a portable JSON copy of the central's database.

Independent of SQLite or PostgreSQL. Envelope (``format_version`` 1)::

    {"format": "ferryway-catalog", "format_version": 1, "schema_revision": "0003",
     "ferryway_version": "0.0.0", "created_at": "<ISO 8601 UTC>",
     "tables": [{"name": "users", "columns": [{"name": "id", "type": "uuid"}, ...],
                 "rows": [["0190...", ...], ...]}, ...]}

Tables are listed parents first. Column types: ``uuid`` (text), ``datetime`` (ISO 8601, UTC),
``binary`` (base64), ``json``, ``bool``, ``int``, ``float``, ``str``. The importer decodes by these
declared types, so it does not depend on the models of the running version.

Every table of the models is exported (tables added by later stages too), except
:data:`EXCLUDED_TABLES`; settings whose key starts with one of
:data:`EXCLUDED_SETTING_PREFIXES` are left out. A table present in the database without a model
stops the export. Encrypted columns are copied as ciphertext with their row ids, so they open
again with the same master key (their associated data is ``table:column:row-id``).

The document holds password hashes and encrypted secrets: it is only ever written into a
restic repository encrypted with the catalog key, and never logged.
"""

import base64
import hashlib
import hmac
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from alembic.runtime.migration import MigrationContext
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    Uuid,
    inspect,
    select,
)
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.types import TypeEngine

from ferryway_central import __version__, clock
from ferryway_central.db.engine import SQLITE_READ_ONLY
from ferryway_central.db.models import Base
from ferryway_central.db.types import UTCDateTime

FORMAT = "ferryway-catalog"
FORMAT_VERSION = 1
FILENAME = "ferryway-catalog.json"
"""Name of the document inside the catalog snapshot (path ``/ferryway-catalog.json``)."""

EXCLUDED_TABLES = frozenset(
    {
        "sessions",
        "mfa_challenges",
        "instance_lease",
        "login_states",
        "enrollment_tokens",
        "data_grants",
    }
)
"""Short-lived rows. ``instance_lease`` in particular must never be restored: the running
central would lose its own lease and stop; ``data_grants`` (stage 5) belong to operations of
the old central and must never let a node reach a repository of the restored one."""

EXCLUDED_SETTING_PREFIXES = ("setup.", "catalog.", "recovery.")
"""Wizard state and the state of this installation's catalog copies and recovery report."""

SETTINGS_TABLE = "settings"
_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_INSERT_CHUNK = 500

TYPES: Mapping[str, TypeEngine[Any]] = {
    "uuid": Uuid(),
    "datetime": UTCDateTime(),
    "binary": LargeBinary(),
    "json": JSON(),
    "bool": Boolean(),
    "int": BigInteger(),
    "float": Float(),
    "str": Text(),
}


class CatalogError(Exception):
    """The catalog cannot be written or read. ``code`` is a stable machine code; the message
    never contains catalog content."""

    def __init__(self, message: str, *, code: str = "catalog_invalid") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class TableData:
    """Rows hold Python values (UUID, aware datetime, bytes...); :meth:`Catalog.to_json`
    encodes them by the declared column types."""

    name: str
    columns: list[tuple[str, str]]
    rows: list[list[Any]] = field(repr=False)


@dataclass(repr=False)
class Catalog:
    schema_revision: str
    ferryway_version: str
    created_at: datetime
    tables: list[TableData]
    format_version: int = FORMAT_VERSION

    def __repr__(self) -> str:
        return f"Catalog(schema_revision={self.schema_revision!r}, tables={len(self.tables)})"

    def counts(self) -> dict[str, int]:
        return {t.name: len(t.rows) for t in self.tables}

    def table(self, name: str) -> TableData | None:
        return next((t for t in self.tables if t.name == name), None)

    def to_json(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            "format_version": self.format_version,
            "schema_revision": self.schema_revision,
            "ferryway_version": self.ferryway_version,
            "created_at": self.created_at.isoformat(),
            "tables": [_table_json(t) for t in self.tables],
        }


def _table_json(t: TableData) -> dict[str, Any]:
    kinds = [kind for _name, kind in t.columns]
    return {
        "name": t.name,
        "columns": [{"name": n, "type": kind} for n, kind in t.columns],
        "rows": [[encode_value(k, v) for k, v in zip(kinds, row, strict=True)] for row in t.rows],
    }


# --- types -------------------------------------------------------------------------------


def type_name(column_type: TypeEngine[Any]) -> str:
    """Portable type name of a model column type."""
    if isinstance(column_type, Uuid):
        return "uuid"
    if isinstance(column_type, (UTCDateTime, DateTime)):
        return "datetime"
    if isinstance(column_type, LargeBinary):
        return "binary"
    if isinstance(column_type, JSON):
        return "json"
    if isinstance(column_type, Boolean):
        return "bool"
    if isinstance(column_type, Integer):
        return "int"
    if isinstance(column_type, Float):
        return "float"
    if isinstance(column_type, String):
        return "str"
    raise CatalogError(f"column type {type(column_type).__name__} has no catalog mapping")


def encode_value(kind: str, value: Any) -> Any:
    if value is None:
        return None
    if kind == "uuid":
        return str(value)
    if kind == "datetime":
        assert isinstance(value, datetime)
        return value.isoformat()
    if kind == "binary":
        return base64.b64encode(bytes(value)).decode("ascii")
    return value


def decode_value(kind: str, value: Any) -> Any:
    """Inverse of :func:`encode_value`; raises ValueError or TypeError on a bad value."""
    if value is None:
        return None
    match kind:
        case "uuid":
            return UUID(str(value))
        case "datetime":
            parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                raise ValueError("naive datetime")
            return parsed
        case "binary":
            return base64.b64decode(str(value), validate=True)
        case "bool":
            if not isinstance(value, bool):
                raise TypeError("not a boolean")
            return value
        case "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError("not an integer")
            return value
        case "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError("not a number")
            return float(value)
        case "str":
            if not isinstance(value, str):
                raise TypeError("not a string")
            return value
        case _:
            return value


# --- export ------------------------------------------------------------------------------


def _excluded_setting(key: str) -> bool:
    return key.startswith(EXCLUDED_SETTING_PREFIXES)


def read_tables(conn: Connection) -> Catalog:
    """Read the whole database through ``conn`` (run it inside one transaction)."""
    insp = inspect(conn)
    present = set(insp.get_table_names()) - {"alembic_version"}
    modeled = {t.name for t in Base.metadata.sorted_tables}
    unknown = sorted(present - modeled)
    if unknown:
        raise CatalogError(
            f"tables without a model cannot be exported: {', '.join(unknown)}",
            code="catalog_unknown_table",
        )
    revision = MigrationContext.configure(conn).get_current_revision()
    if revision is None:
        raise CatalogError("the database has no schema revision", code="catalog_no_schema")
    tables: list[TableData] = []
    for table in Base.metadata.sorted_tables:
        if table.name in EXCLUDED_TABLES or table.name not in present:
            continue
        db_columns = {c["name"] for c in insp.get_columns(table.name)}
        extra = db_columns - set(table.columns.keys())
        if extra:
            raise CatalogError(
                f"columns without a model in {table.name}: {', '.join(sorted(extra))}",
                code="catalog_unknown_table",
            )
        columns = [c for c in table.columns if c.name in db_columns]
        kinds = [type_name(c.type) for c in columns]
        order = [c for c in table.primary_key.columns if c.name in db_columns]
        result = conn.execute(select(*columns).order_by(*order))
        rows: list[list[Any]] = []
        key_index = (
            next((i for i, c in enumerate(columns) if c.name == "key"), None)
            if table.name == SETTINGS_TABLE
            else None
        )
        for row in result:
            if key_index is not None and _excluded_setting(str(row[key_index])):
                continue
            rows.append(list(row))
        tables.append(
            TableData(table.name, [(c.name, k) for c, k in zip(columns, kinds, strict=True)], rows)
        )
    return Catalog(
        schema_revision=revision,
        ferryway_version=__version__,
        created_at=clock.utcnow(),
        tables=tables,
    )


async def read_catalog(engine: AsyncEngine) -> Catalog:
    """A consistent copy of the database: one transaction, ``REPEATABLE READ`` on PostgreSQL
    (one snapshot for every statement), a deferred read transaction on SQLite (WAL: one
    snapshot, writers are not blocked while a large database is read)."""
    async with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn = await conn.execution_options(isolation_level="REPEATABLE READ")
        else:
            conn = await conn.execution_options(**{SQLITE_READ_ONLY: True})
        async with conn.begin():
            return await conn.run_sync(read_tables)


def encode(catalog: Catalog) -> bytes:
    """Canonical UTF-8 JSON of the document."""
    return json.dumps(
        catalog.to_json(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def content_digest(catalog: Catalog, key: bytes) -> str:
    """HMAC-SHA256 (hex) of the content without ``created_at``: equal digests mean an
    identical catalog. Keyed, so the stored value says nothing about the content."""
    body = catalog.to_json()
    body.pop("created_at", None)
    data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, data, hashlib.sha256).hexdigest()


# --- import ------------------------------------------------------------------------------


def _bad(reason: str) -> CatalogError:
    return CatalogError(f"the catalog is not valid: {reason}", code="catalog_invalid")


def decode(data: bytes) -> Catalog:
    """Parse and check a catalog document (structure and value types)."""
    try:
        body = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise _bad("not JSON") from None
    if not isinstance(body, dict) or body.get("format") != FORMAT:
        raise _bad("not a Ferryway catalog")
    version = body.get("format_version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise _bad("no format version")
    if version > FORMAT_VERSION:
        raise CatalogError(
            f"the catalog uses format {version}, newer than this Ferryway understands "
            f"({FORMAT_VERSION}); install the Ferryway version that wrote it, or a newer one",
            code="catalog_too_new",
        )
    revision = body.get("schema_revision")
    if not isinstance(revision, str) or not revision or len(revision) > 64:
        raise _bad("no schema revision")
    try:
        created_at = datetime.fromisoformat(str(body.get("created_at")))
    except ValueError:
        raise _bad("no creation date") from None
    if created_at.tzinfo is None:
        raise _bad("creation date without time zone")
    raw_tables = body.get("tables")
    if not isinstance(raw_tables, list):
        raise _bad("no tables")
    tables: list[TableData] = []
    seen: set[str] = set()
    for raw in raw_tables:
        tables.append(_decode_table(raw, seen))
    return Catalog(
        schema_revision=revision,
        ferryway_version=str(body.get("ferryway_version", ""))[:64],
        created_at=created_at,
        tables=tables,
        format_version=version,
    )


def _decode_table(raw: Any, seen: set[str]) -> TableData:
    if not isinstance(raw, dict):
        raise _bad("table entry is not an object")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name) or name in seen:
        raise _bad("bad or repeated table name")
    seen.add(name)
    raw_columns = raw.get("columns")
    if not isinstance(raw_columns, list) or not raw_columns:
        raise _bad(f"table {name} has no columns")
    columns: list[tuple[str, str]] = []
    for col in raw_columns:
        if not isinstance(col, dict):
            raise _bad(f"bad column in {name}")
        cname, ctype = col.get("name"), col.get("type")
        if not isinstance(cname, str) or not _NAME_RE.match(cname) or ctype not in TYPES:
            raise _bad(f"bad column in {name}")
        columns.append((cname, str(ctype)))
    if len({c for c, _ in columns}) != len(columns):
        raise _bad(f"repeated column in {name}")
    raw_rows = raw.get("rows")
    if not isinstance(raw_rows, list):
        raise _bad(f"table {name} has no rows list")
    rows: list[list[Any]] = []
    for row in raw_rows:
        if not isinstance(row, list) or len(row) != len(columns):
            raise _bad(f"a row of {name} does not match its columns")
        try:
            rows.append([decode_value(k, v) for (_c, k), v in zip(columns, row, strict=True)])
        except (ValueError, TypeError):
            raise _bad(f"a value in {name} does not match its column type") from None
    return TableData(name, columns, rows)


def check_against_schema(conn: Connection, catalog: Catalog) -> None:
    """Every table and column of ``catalog`` must exist in the schema ``conn`` sees."""
    insp = inspect(conn)
    present = set(insp.get_table_names())
    for table in catalog.tables:
        if table.name in EXCLUDED_TABLES:
            continue
        if table.name not in present:
            raise _bad(f"table {table.name} does not exist at schema {catalog.schema_revision}")
        db_columns = {c["name"] for c in insp.get_columns(table.name)}
        missing = [c for c, _ in table.columns if c not in db_columns]
        if missing:
            raise _bad(f"columns of {table.name} do not exist at {catalog.schema_revision}")


def _chunks(rows: Sequence[list[Any]], size: int) -> Iterable[Sequence[list[Any]]]:
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


_JSON_SQL_NULL = JSON(none_as_null=True)


def _load_type(kind: str, nullable: bool) -> TypeEngine[Any]:
    """The type a column is loaded with. A missing JSON value becomes SQL NULL in a nullable
    column (so ``IS NULL`` filters behave as before the restore; the export cannot tell SQL
    NULL from JSON ``null``) and JSON ``null`` in a NOT NULL column."""
    if kind == "json" and nullable:
        return _JSON_SQL_NULL
    return TYPES[kind]


def load_tables(conn: Connection, catalog: Catalog) -> None:
    """Insert the catalog rows into the (empty) schema ``conn`` sees, parents first."""
    check_against_schema(conn, catalog)
    insp = inspect(conn)
    for data in catalog.tables:
        if data.name in EXCLUDED_TABLES or not data.rows:
            continue
        nullable = {c["name"]: bool(c.get("nullable", True)) for c in insp.get_columns(data.name)}
        table = Table(
            data.name,
            MetaData(),
            *[Column(name, _load_type(kind, nullable[name])) for name, kind in data.columns],
        )
        names = [name for name, _ in data.columns]
        key_index = names.index("key") if data.name == SETTINGS_TABLE and "key" in names else None
        rows = [
            row
            for row in data.rows
            if key_index is None or not _excluded_setting(str(row[key_index]))
        ]
        for chunk in _chunks(rows, _INSERT_CHUNK):
            conn.execute(table.insert(), [dict(zip(names, row, strict=True)) for row in chunk])
