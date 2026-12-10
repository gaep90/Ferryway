"""Alembic environment. Driven by :mod:`ferryway_central.db.migrate`, never by alembic.ini.

The caller passes an open synchronous connection (from ``AsyncConnection.run_sync``) in
``config.attributes["connection"]``; see the Alembic cookbook "Programmatic API use
(connection sharing) With Asyncio".
"""

from typing import Any, Literal

from alembic import context
from alembic.autogenerate.api import AutogenContext
from alembic.operations.ops import MigrationScript
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection

from ferryway_central.db.models import Base
from ferryway_central.db.types import UTCDateTime


def render_item(type_: str, obj: Any, autogen_context: AutogenContext) -> str | Literal[False]:
    """Render project types by name with an import, instead of a dotted module path."""
    if type_ == "type" and isinstance(obj, UTCDateTime):
        autogen_context.imports.add("from ferryway_central.db.types import UTCDateTime")
        return "UTCDateTime()"
    return False


def process_revision_directives(
    ctx: MigrationContext, _revision: Any, directives: list[MigrationScript]
) -> None:
    """Sequential revision ids: 0001, 0002, ... A head that is not a number (a parallel
    track's ``s5_0001``) keeps Alembic's generated id: rename it by hand."""
    head = ScriptDirectory.from_config(context.config).get_current_head()
    if head is None:
        directives[0].rev_id = "0001"
    elif head.isdigit():
        directives[0].rev_id = f"{int(head) + 1:04d}"


connection = context.config.attributes.get("connection")
if not isinstance(connection, Connection):
    raise RuntimeError("run migrations through ferryway_central.db.migrate")
if context.is_offline_mode():
    raise RuntimeError("offline migrations are not supported")

context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    render_as_batch=connection.dialect.name == "sqlite",
    compare_type=True,
    render_item=render_item,
    process_revision_directives=process_revision_directives,
)
with context.begin_transaction():
    context.run_migrations()
