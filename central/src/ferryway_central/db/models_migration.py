"""ORM model of phase 2 (central side): the migration of a stack to another node
(docs/dev/phase2-design.md, "Data model").

Revision ``stack_migrations`` adds the table and nullable back-reference columns on existing tables:
``operations.migration_id``, ``backup_copies.migration_id``, ``hot`` and ``image_refs``,
``stack_key_claims.migration_id`` and ``nodes.agent_operation_types``. As in stages 4 to 10,
those columns carry no foreign key and no check constraint: adding either would rebuild the
table on SQLite, and a rebuild with foreign keys on runs the ``ON DELETE`` actions of the
tables that refer to it. The rule "``hot`` only on a ``migration`` copy" is kept in code.

No column holds definition text, an environment value, a password or a file name inside a
path.
"""

import enum
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Entity, _in


class MigrationState(enum.StrEnum):
    CHECKING = "checking"
    READY = "ready"
    PRECOPYING = "precopying"
    PRECOPIED = "precopied"
    SWITCH_CHECKING = "switch_checking"
    SWITCHING = "switching"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    ROLLBACK_FAILED = "rollback_failed"
    PENDING_CONFIRMATION = "pending_confirmation"
    RETURNING = "returning"
    CLEANING = "cleaning"
    CLOSED = "closed"
    RETURNED = "returned"
    CANCELLED = "cancelled"
    FAILED = "failed"


FINAL_STATES = (
    MigrationState.CLOSED.value,
    MigrationState.RETURNED.value,
    MigrationState.CANCELLED.value,
    MigrationState.FAILED.value,
)

_OPEN = "state NOT IN ('closed', 'returned', 'cancelled', 'failed')"


class StackMigration(Entity):
    """One migration of a stack from its node (``origin_node_id``) to ``target_node_id``: the
    plan, its checks and the record of its stretches (pre-copy, switch, return, cleanup), each
    a parent operation of its own. ``result`` is the run's safe state bag."""

    __tablename__ = "stack_migrations"
    __table_args__ = (
        CheckConstraint(_in("state", MigrationState), name="state"),
        Index(
            "uq_stack_migrations_open",
            "stack_id",
            unique=True,
            sqlite_where=text(_OPEN),
            postgresql_where=text(_OPEN),
        ),
    )

    # --- plan ---
    state: Mapped[str] = mapped_column(
        String(24), default=MigrationState.CHECKING.value, index=True
    )
    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    origin_node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"))
    target_node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"))
    created_by: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime | None]
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    """``[{kind: volume|bind, source, target, size, excluded}]``: names and paths only."""
    choices: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    """``{accepted: [row id], macvlan_parents: {network: interface}}``."""
    recreate_route: Mapped[str | None] = mapped_column(String(32))
    route_reason: Mapped[str | None] = mapped_column(String(64))
    expected_key: Mapped[str | None] = mapped_column(String(512))
    preflight: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """``{checks: [row], children: {name: operation id}, facts: {...}}``: safe values only."""
    network_specs: Mapped[bytes | None] = mapped_column(LargeBinary)
    """The exact settings of the networks (:mod:`ferryway_central.migration.specs`), sealed."""
    preflight_at: Mapped[datetime | None]
    generation: Mapped[int] = mapped_column(Integer, default=0)
    retry_of: Mapped[UUID | None] = mapped_column(
        ForeignKey("stack_migrations.id", ondelete="SET NULL")
    )
    # --- Portainer's Git updates of the old stack (``portainer_routes_backup``) ---
    origin_auto_update: Mapped[bytes | None] = mapped_column(LargeBinary)
    """The stack's ``AutoUpdate`` as Portainer had it, sealed: it holds the webhook's id, which
    is enough to redeploy the stack. Cleared once put back or dropped."""
    updates_state: Mapped[str | None] = mapped_column(String(16))
    """``suspended``, ``restore_pending``, ``restored``, ``dropped``; None: nothing to pause."""
    # --- run ---
    source_copy_id: Mapped[UUID | None]
    hot_copy_id: Mapped[UUID | None]
    final_copy_id: Mapped[UUID | None]
    image_copy_ids: Mapped[list[str] | None] = mapped_column(JSON)
    precopy_operation_id: Mapped[UUID | None]
    switch_operation_id: Mapped[UUID | None]
    return_operation_id: Mapped[UUID | None]
    cleanup_operation_id: Mapped[UUID | None]
    stop_operation_id: Mapped[UUID | None]
    """C1's ``stack.stop`` on the old node: the ``RELOCATE`` hold the old stack is kept under."""
    arrival_stop_id: Mapped[UUID | None]
    step: Mapped[str | None] = mapped_column(String(32))
    phase: Mapped[str | None] = mapped_column(String(32))
    phase_until: Mapped[datetime | None]
    origin_action: Mapped[str | None] = mapped_column(String(16))
    origin_was_running: Mapped[bool | None] = mapped_column(Boolean)
    previous_policies: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    stopped_containers: Mapped[list[str] | None] = mapped_column(JSON)
    origin_portainer_stack_id: Mapped[int | None] = mapped_column(Integer)
    origin_portainer_instance_id: Mapped[UUID | None]
    portainer_stack_id_created: Mapped[int | None] = mapped_column(Integer)
    portainer_create_sent_at: Mapped[datetime | None]
    recreated_key: Mapped[str | None] = mapped_column(String(512))
    first_stop_at: Mapped[datetime | None]
    switched_at: Mapped[datetime | None]
    downtime_ms: Mapped[int | None] = mapped_column(BigInteger)
    confirmed_at: Mapped[datetime | None]
    confirmed_by: Mapped[str | None] = mapped_column(String(64))
    closed_at: Mapped[datetime | None]
    failure_step: Mapped[str | None] = mapped_column(String(32))
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    arrival_objects: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    """Ledger of the arrival node: ``[{kind, name, created, filled, at}]``."""
    removed: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """What phase D or a removal left and removed: object names and reasons only."""
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """The run's state bag: current child, queues, flags (safe values only)."""
