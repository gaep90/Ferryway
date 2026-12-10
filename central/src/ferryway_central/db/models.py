"""ORM models (stage 2: users, credentials, sessions, settings, audit, CA, lease; stage 3:
nodes, node certificates, enrolment tokens).

Conventions: UUIDv7 primary keys assigned at construction (so encrypted columns can use the
row id in their associated data before a flush), aware UTC timestamps (:class:`UTCDateTime`),
named constraints (needed by SQLite batch migrations). Encrypted columns are ``LargeBinary``
written with :func:`ferryway_central.security.crypto.seal` and must never appear in API
schemas. Every schema change needs an Alembic revision in ``db/migrations/versions``.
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
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Mapper, mapped_column, validates

from ferryway_central.clock import utcnow
from ferryway_central.db.types import UTCDateTime
from ferryway_central.ids import uuid7

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Role(enum.StrEnum):
    ADMIN = "admin"
    OBSERVER = "observer"


class Language(enum.StrEnum):
    EN = "en"
    IT = "it"


class MfaPurpose(enum.StrEnum):
    LOGIN = "login"
    ENROL = "enrol"


class Outcome(enum.StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


class NodeStatus(enum.StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


class CertificateStatus(enum.StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    REVOKED = "revoked"


def _in(column: str, values: type[enum.StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(v.value) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map: ClassVar[dict[Any, Any]] = {datetime: UTCDateTime(), UUID: Uuid()}


@event.listens_for(Base, "init", propagate=True)
def _assign_uuid(target: Any, _args: Any, kwargs: dict[str, Any]) -> None:
    """Give UUID primary keys a value at construction (explicit ``id=`` still wins)."""
    table = getattr(target, "__table__", None)
    if table is not None and "id" in table.c and isinstance(table.c["id"].type, Uuid):
        kwargs.setdefault("id", uuid7())


class Entity(Base):
    """Abstract base: UUIDv7 ``id`` and ``created_at``."""

    __abstract__ = True

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


def _user_fk() -> Mapped[UUID]:
    return mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)


# --- identity and credentials ----------------------------------------------------------


class User(Entity):
    """Identity only; credentials live in their own tables (ready for OIDC)."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(_in("role", Role), name="role"),
        CheckConstraint(_in("language", Language), name="language"),
    )

    username: Mapped[str] = mapped_column(String(64))
    # Case-insensitive uniqueness: always the casefolded username, set by the validator.
    username_key: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(16))
    language: Mapped[str] = mapped_column(String(8), default=Language.EN.value)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)

    @staticmethod
    def key_for(username: str) -> str:
        """Lookup key of a username (use it in queries: ``User.username_key == key_for(x)``)."""
        return username.casefold()

    @validates("username")
    def _set_key(self, _key: str, value: str) -> str:
        self.username_key = self.key_for(value)
        return value


class PasswordCredential(Entity):
    __tablename__ = "password_credentials"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    hash: Mapped[str] = mapped_column(String(255))  # argon2id encoded hash
    changed_at: Mapped[datetime] = mapped_column(default=utcnow)


class TotpCredential(Entity):
    __tablename__ = "totp_credentials"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    secret: Mapped[bytes] = mapped_column(LargeBinary)  # encrypted
    confirmed_at: Mapped[datetime | None]
    last_used_step: Mapped[int | None] = mapped_column(BigInteger)


class RecoveryCode(Entity):
    __tablename__ = "recovery_codes"

    COUNT: ClassVar[int] = 10

    user_id: Mapped[UUID] = _user_fk()
    code_hash: Mapped[str] = mapped_column(String(255))  # argon2id encoded hash
    used_at: Mapped[datetime | None]


class ExternalIdentity(Entity):
    """Reserved for OIDC; empty in stage 2."""

    __tablename__ = "external_identities"
    __table_args__ = (UniqueConstraint("provider", "subject"),)

    user_id: Mapped[UUID] = _user_fk()
    provider: Mapped[str] = mapped_column(String(64))
    subject: Mapped[str] = mapped_column(String(255))


class LoginState(Entity):
    __tablename__ = "login_states"

    MAX_FAILURES: ClassVar[int] = 5
    LOCK_DURATION: ClassVar[timedelta] = timedelta(minutes=5)

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), unique=True)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None]


class MfaChallenge(Entity):
    __tablename__ = "mfa_challenges"
    __table_args__ = (CheckConstraint(_in("purpose", MfaPurpose), name="purpose"),)

    TTL: ClassVar[timedelta] = timedelta(minutes=5)
    MAX_ATTEMPTS: ClassVar[int] = 5

    user_id: Mapped[UUID] = _user_fk()
    purpose: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class UserSession(Entity):
    """Server-side web session. Only the SHA-256 (hex) of the cookie token is stored."""

    __tablename__ = "sessions"

    IDLE_TIMEOUT: ClassVar[timedelta] = timedelta(minutes=30)
    ABSOLUTE_TIMEOUT: ClassVar[timedelta] = timedelta(hours=12)

    user_id: Mapped[UUID] = _user_fk()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    last_used_at: Mapped[datetime] = mapped_column(default=utcnow)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    revoked_at: Mapped[datetime | None]

    def expires_at(self) -> datetime:
        """Moment the session stops being valid (ignoring revocation)."""
        return min(self.last_used_at + self.IDLE_TIMEOUT, self.created_at + self.ABSOLUTE_TIMEOUT)


# --- settings, audit, CA, lease --------------------------------------------------------


class Setting(Base):
    """Typed access through :mod:`ferryway_central.settings_store`."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class AuditEntry(Base):
    """Append-only audit log. Written only by :func:`ferryway_central.audit.record`."""

    __tablename__ = "audit_entries"
    __table_args__ = (CheckConstraint(_in("outcome", Outcome), name="outcome"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(64), index=True)  # user id or "system"
    actor_name: Mapped[str | None] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str | None] = mapped_column(String(256))
    ip: Mapped[str | None] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON)


@event.listens_for(AuditEntry, "before_update")
def _audit_is_append_only(_mapper: Mapper[Any], _conn: Any, _target: AuditEntry) -> None:
    raise RuntimeError("audit entries are append-only")


class CertificateAuthority(Entity):
    """The private CA (one row). ``key_pem`` is encrypted."""

    __tablename__ = "certificate_authorities"

    cert_pem: Mapped[str] = mapped_column(Text)
    key_pem: Mapped[bytes] = mapped_column(LargeBinary)


class InstanceLease(Base):
    """Single running instance lease; see :mod:`ferryway_central.instance`."""

    __tablename__ = "instance_lease"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    holder: Mapped[UUID]
    heartbeat_at: Mapped[datetime]


# --- nodes (stage 3) ---------------------------------------------------------------------


class Node(Entity):
    """A Docker node with an enrolled agent. Never deleted from the table: ``deleted_at`` marks
    a node removed from the interface (its history rows stay). ``name`` is unique among the
    nodes that are not deleted (partial unique index). Agent and Docker fields come from the
    agent's Hello and heartbeats; ``connected`` is informational (the live state is the
    connection registry)."""

    __tablename__ = "nodes"
    __table_args__ = (
        CheckConstraint(_in("status", NodeStatus), name="status"),
        Index(
            "uq_nodes_name_live",
            "name",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default=NodeStatus.ACTIVE.value)
    revoked_at: Mapped[datetime | None]
    deleted_at: Mapped[datetime | None]
    agent_version: Mapped[str | None] = mapped_column(String(64))
    protocol_version: Mapped[int | None] = mapped_column(Integer)
    docker_version: Mapped[str | None] = mapped_column(String(64))
    docker_api_version: Mapped[str | None] = mapped_column(String(16))
    docker_engine_id: Mapped[str | None] = mapped_column(String(128))
    architecture: Mapped[str | None] = mapped_column(String(16))
    last_seen_at: Mapped[datetime | None]
    connected: Mapped[bool] = mapped_column(Boolean, default=False)
    clock_skew_ms: Mapped[int | None] = mapped_column(BigInteger)
    docker_reachable: Mapped[bool | None] = mapped_column(Boolean)
    docker_error: Mapped[str | None] = mapped_column(String(512))
    # Reserved for stage 4 (Portainer); no foreign key until that table exists.
    portainer_instance_id: Mapped[UUID | None]
    portainer_endpoint_id: Mapped[int | None] = mapped_column(Integer)


class Certificate(Entity):
    """A node client certificate. At most one ``active`` per node (partial unique index, and
    checked in code). ``serial`` is lower-case hex; ``fingerprint_sha256`` the lower-case hex
    SHA-256 of the DER certificate, as forwarded by the internal proxy."""

    __tablename__ = "certificates"
    __table_args__ = (
        CheckConstraint(_in("status", CertificateStatus), name="status"),
        Index(
            "uq_certificates_node_active",
            "node_id",
            unique=True,
            sqlite_where=text("status = 'active'"),
            postgresql_where=text("status = 'active'"),
        ),
    )

    node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), index=True)
    serial: Mapped[str] = mapped_column(String(64), unique=True)
    fingerprint_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    not_before: Mapped[datetime]
    not_after: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(16))
    revoked_at: Mapped[datetime | None]


class EnrollmentToken(Entity):
    """One-time enrolment token. Only the SHA-256 (hex) of the token is stored. ``used_at`` is
    set by the first enrolment attempt that presents it, successful or not; ``node_id`` by a
    successful one."""

    __tablename__ = "enrollment_tokens"

    TTL: ClassVar[timedelta] = timedelta(minutes=15)

    name: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_by: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    expires_at: Mapped[datetime] = mapped_column(index=True)
    used_at: Mapped[datetime | None]
    node_id: Mapped[UUID | None] = mapped_column(ForeignKey("nodes.id", ondelete="SET NULL"))
