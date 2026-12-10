"""ORM models of stage 5: destinations, the stack's choice of destination, repositories and
data grants. Same conventions as :mod:`ferryway_central.db.models` (UUIDv7 ids assigned at
construction, aware UTC timestamps, named constraints). Imported by
:mod:`ferryway_central.db` so that ``Base.metadata`` always holds these tables.

``Destination.secrets`` is encrypted (:func:`ferryway_central.security.crypto.seal`, a JSON
object) and never appears in an API schema or a log line.
"""

import enum
from datetime import datetime, timedelta
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Base, Entity, _in


class DestinationKind(enum.StrEnum):
    """``local`` is a path inside the central container (an NFS share mounted on the host and
    bound in is a ``local`` destination too)."""

    LOCAL = "local"
    SMB = "smb"
    SFTP = "sftp"
    FTP = "ftp"
    S3 = "s3"


class DestinationRole(enum.StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    """Phase 3 (owner decision of 10 Dec): refused by the API until then."""


class DestinationStatus(enum.StrEnum):
    OK = "ok"
    FAILING = "failing"
    DISABLED = "disabled"


class RepositoryStatus(enum.StrEnum):
    READY = "ready"
    MISSING = "missing"
    PASSWORD_MISMATCH = "password_mismatch"  # noqa: S105 - a state name, not a value
    UNREACHABLE = "unreachable"
    CHECK_FAILED = "check_failed"


class GrantMode(enum.StrEnum):
    WRITE = "write"
    """Backup: GET, HEAD, POST (new files), DELETE of lock files."""
    READ = "read"
    """Restore: GET and HEAD only (the node runs restic with ``--no-lock``)."""


class GrantEndReason(enum.StrEnum):
    FINISHED = "finished"
    CANCELLED = "cancelled"
    REVOKED = "revoked"
    EXPIRED = "expired"


class Destination(Entity):
    """A place where repositories live. ``params`` is plain (host, user, share...);
    ``secrets`` the encrypted JSON of passwords and keys. ``root`` is the folder inside the
    remote under which Ferryway keeps ``repos/`` (and, later, ``catalog/``)."""

    __tablename__ = "destinations"
    __table_args__ = (
        CheckConstraint(_in("kind", DestinationKind), name="kind"),
        CheckConstraint(_in("role", DestinationRole), name="role"),
        CheckConstraint(_in("status", DestinationStatus), name="status"),
    )

    name: Mapped[str] = mapped_column(String(64), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    role: Mapped[str] = mapped_column(String(16), default=DestinationRole.PRIMARY.value)
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    secrets: Mapped[bytes | None] = mapped_column(LargeBinary)  # encrypted JSON object
    root: Mapped[str] = mapped_column(String(255), default="ferryway")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default=DestinationStatus.OK.value)
    status_since: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(512))
    last_test_at: Mapped[datetime | None]
    last_test_result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    space_total: Mapped[int | None] = mapped_column(BigInteger)
    space_used: Mapped[int | None] = mapped_column(BigInteger)
    space_free: Mapped[int | None] = mapped_column(BigInteger)
    space_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class StackDestination(Base):
    """The one destination a stack uses (owner decision of 10 Dec). A table of its own rather
    than a column of ``stacks``: a foreign key added to ``stacks`` would rebuild that table on
    SQLite (see migration 0003)."""

    __tablename__ = "stack_destinations"

    stack_id: Mapped[UUID] = mapped_column(
        ForeignKey("stacks.id", ondelete="CASCADE"), primary_key=True
    )
    destination_id: Mapped[UUID] = mapped_column(
        ForeignKey("destinations.id", ondelete="RESTRICT"), index=True
    )
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class Repository(Entity):
    """The restic repository of a stack on a destination, at ``<root>/repos/<id>``. The
    password is never stored: it is derived from the master key and the id."""

    __tablename__ = "repositories"
    __table_args__ = (
        CheckConstraint(_in("status", RepositoryStatus), name="status"),
        UniqueConstraint("stack_id", "destination_id"),
    )

    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="RESTRICT"), index=True)
    destination_id: Mapped[UUID] = mapped_column(
        ForeignKey("destinations.id", ondelete="RESTRICT"), index=True
    )
    path: Mapped[str] = mapped_column(String(255))
    """Relative to the destination root: ``repos/<id>``."""
    status: Mapped[str] = mapped_column(String(32))
    restic_id: Mapped[str | None] = mapped_column(String(64))
    chunker_polynomial: Mapped[str | None] = mapped_column(String(32))
    repo_version: Mapped[int | None] = mapped_column(Integer)
    last_check_at: Mapped[datetime | None]
    last_check_result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class DataGrant(Entity):
    """Permission of a node to reach one repository through the data route, while the
    operation assigned to it runs (owner decision of 10 Dec). Created by the stage that sends
    the operation (:func:`ferryway_central.destinations.grants.create`)."""

    __tablename__ = "data_grants"
    __table_args__ = (
        CheckConstraint(_in("mode", GrantMode), name="mode"),
        CheckConstraint(_in("end_reason", GrantEndReason), name="end_reason"),
    )

    AFTER_DEADLINE: ClassVar[timedelta] = timedelta(minutes=10)

    operation_id: Mapped[UUID] = mapped_column(
        ForeignKey("operations.id", ondelete="CASCADE"), index=True
    )
    node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), index=True)
    repository_id: Mapped[UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True
    )
    mode: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime]
    ended_at: Mapped[datetime | None]
    end_reason: Mapped[str | None] = mapped_column(String(16))
