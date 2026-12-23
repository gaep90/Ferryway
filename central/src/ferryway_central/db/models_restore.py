"""ORM models of stage 10 (central side): restore plans and their runs, stack key claims and
the node history of a stack (docs/dev/stage10-central-design.md, "Data model").

The stage 4 :class:`~ferryway_central.db.models.Operation` gains ``parent_id`` and
``restore_id`` and stage 6's :class:`~ferryway_central.db.models_operations.BackupCopy` gains
``restore_id`` (nullable columns, revision ``0011``). No row here holds definition text,
an environment value or a password.
"""

import enum
from collections.abc import Iterable, Mapping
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

from ferryway_central.db.models import Entity, Operation, _in


class RestoreState(enum.StrEnum):
    DRAFT = "draft"
    CHECKING = "checking"
    READY = "ready"
    STARTED = "started"
    DISCARDED = "discarded"


class RestoreMode(enum.StrEnum):
    IN_PLACE = "in_place"
    NEW_VOLUMES = "new_volumes"
    FULL_STACK = "full_stack"


class RecreateRoute(enum.StrEnum):
    PORTAINER = "portainer"
    AGENT_COMPOSE = "agent_compose"
    AGENT_DESCRIPTION = "agent_description"


class OriginAction(enum.StrEnum):
    STOPPED = "stopped"
    ALREADY_STOPPED = "already_stopped"
    UNREACHABLE = "unreachable"


class ClaimKind(enum.StrEnum):
    RESERVED = "reserved"
    REMNANT = "remnant"


class Restore(Entity):
    """A restore plan (``draft`` to ``ready``) and, once started, the record of its run; the
    parent operation (type ``restore``) is ``operation_id``. Kept 180 days like operations."""

    __tablename__ = "restores"
    __table_args__ = (
        CheckConstraint(_in("state", RestoreState), name="state"),
        CheckConstraint(_in("mode", RestoreMode), name="mode"),
    )

    state: Mapped[str] = mapped_column(String(16), default=RestoreState.DRAFT.value)
    mode: Mapped[str] = mapped_column(String(16))
    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    copy_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("backup_copies.id", ondelete="SET NULL"), index=True
    )
    repository_id: Mapped[UUID | None]
    data_snapshot_id: Mapped[str] = mapped_column(String(64))
    meta_snapshot_id: Mapped[str | None] = mapped_column(String(64))
    source_node_id: Mapped[UUID | None]
    """The stack's node when the plan was made (the origin of a mode 3 restore)."""
    target_node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"))
    operation_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("operations.id", ondelete="SET NULL"), index=True
    )
    created_by: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime]
    # --- choices ---
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    recreate_route: Mapped[str | None] = mapped_column(String(32))
    route_reason: Mapped[str | None] = mapped_column(String(64))
    expected_key: Mapped[str | None] = mapped_column(String(512))
    confirm_overwrite_files: Mapped[bool] = mapped_column(Boolean, default=False)
    skip_safety_copy: Mapped[bool] = mapped_column(Boolean, default=False)
    accepted_warnings: Mapped[list[str]] = mapped_column(JSON, default=list)
    # --- preflight ---
    preflight: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """``{"checks": [{"id", "level", "key", "params"}], "children": {check id: operation id}}``:
    names, paths, counts and setting names only."""
    preflight_at: Mapped[datetime | None]
    # --- run ---
    step: Mapped[str | None] = mapped_column(String(32))
    phase: Mapped[str | None] = mapped_column(String(32))
    phase_until: Mapped[datetime | None]
    safety_copy_id: Mapped[UUID | None]
    stop_operation_id: Mapped[UUID | None]
    """The hold: the ``stack.stop`` operation whose id the agent holds the stack under."""
    arrival_stop_id: Mapped[UUID | None]
    origin_action: Mapped[str | None] = mapped_column(String(16))
    previous_policies: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """Per node: container and policy names only (fallback of the agent's record)."""
    stopped_containers: Mapped[list[str] | None] = mapped_column(JSON)
    data_written: Mapped[bool] = mapped_column(Boolean, default=False)
    portainer_stack_id_created: Mapped[int | None] = mapped_column(Integer)
    portainer_instance_id: Mapped[UUID | None]
    recreated_key: Mapped[str | None] = mapped_column(String(512))
    switched_at: Mapped[datetime | None]
    first_stop_at: Mapped[datetime | None]
    downtime_ms: Mapped[int | None] = mapped_column(BigInteger)
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """Safe summary: per-item restic counts, health states, created objects."""
    # --- Portainer's Git updates of the origin (revision 0014), as in ``stack_migrations`` ---
    origin_auto_update: Mapped[bytes | None] = mapped_column(LargeBinary)
    updates_state: Mapped[str | None] = mapped_column(String(16))


def remnant_runs(containers: Iterable[Mapping[str, Any]]) -> bool:
    """Design points 31 and 43: a container of a remnant runs, or would at the next start of the
    node (a restart policy other than "no")."""
    return any(
        c.get("state") == "running" or c.get("restart_policy") not in ("no", "") for c in containers
    )


class StackKeyClaim(Entity):
    """A stack key on a node that belongs to a stack living elsewhere (``remnant``) or that a
    running restore will create (``reserved``): inventory processing creates no ``Stack``
    for it."""

    __tablename__ = "stack_key_claims"
    __table_args__ = (
        CheckConstraint(_in("kind", ClaimKind), name="kind"),
        Index(
            "uq_stack_key_claims_open",
            "node_id",
            "key",
            unique=True,
            sqlite_where=text("closed_at IS NULL"),
            postgresql_where=text("closed_at IS NULL"),
        ),
    )

    node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(512))
    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    restore_id: Mapped[UUID | None]
    origin_unreachable: Mapped[bool] = mapped_column(Boolean, default=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """Containers and volumes left there (names), when the inventory last showed them."""
    stopped_at: Mapped[datetime | None]
    """When a remnant found running was last stopped again (point 31), once that stop succeeded."""
    closed_at: Mapped[datetime | None]
    closed_reason: Mapped[str | None] = mapped_column(String(16))
    """``switched``, ``rolled_back``, ``forgotten``, ``removed`` (phase 2 cleanup), ..."""
    migration_id: Mapped[UUID | None]
    """The migration that reserved the key or left the remnant (phase 2)."""


class StackNodeHistory(Entity):
    """A stack moved to another node (restore in full on another node; migration later)."""

    __tablename__ = "stack_node_history"

    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    from_node_id: Mapped[UUID | None]
    to_node_id: Mapped[UUID]
    at: Mapped[datetime]
    operation_id: Mapped[UUID | None]
    reason: Mapped[str] = mapped_column(String(16))


_OPEN_RESTORE = "type = 'restore' AND status IN ('pending', 'sent', 'running', 'unknown')"

Index(
    "uq_operations_open_restore",
    Operation.stack_id,
    unique=True,
    sqlite_where=text(_OPEN_RESTORE),
    postgresql_where=text(_OPEN_RESTORE),
)
"""At most one open restore per stack (revision ``0011``)."""
