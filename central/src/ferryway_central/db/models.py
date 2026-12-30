"""ORM models (stage 2: users, credentials, sessions, settings, audit, CA, lease; stage 3:
nodes, node certificates, enrolment tokens; stage 4: operations, node inventories, stacks,
components, definition versions, Portainer instances).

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


class PortainerMatch(enum.StrEnum):
    MATCHED = "matched"
    NONE = "none"
    DUPLICATE_ENGINE_ID = "duplicate_engine_id"


class OperationStatus(enum.StrEnum):
    PENDING = "pending"
    SENT = "sent"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    UNKNOWN = "unknown"

    @classmethod
    def open(cls) -> tuple["OperationStatus", ...]:
        """States of an operation that has not finished."""
        return (cls.PENDING, cls.SENT, cls.RUNNING)


class StackKind(enum.StrEnum):
    """``compose``: a Compose project started outside Portainer; ``portainer``: a Compose
    project matched to a Portainer stack; ``container``: a standalone container (no Compose
    labels), a backup unit of its own (owner decision of 10 Dec)."""

    COMPOSE = "compose"
    PORTAINER = "portainer"
    CONTAINER = "container"


class StackStatus(enum.StrEnum):
    PRESENT = "present"
    MISSING = "missing"


class DefinitionSource(enum.StrEnum):
    PORTAINER = "portainer"
    COMPOSE_FILES = "compose_files"
    DOCKER = "docker"


class DefinitionDrift(enum.StrEnum):
    NONE = "none"
    NEWER = "newer"
    MOVED = "moved"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class ComponentKind(enum.StrEnum):
    CONTAINER = "container"
    VOLUME = "volume"
    BIND = "bind"
    NETWORK = "network"
    IMAGE = "image"


class LockedReason(enum.StrEnum):
    SYSTEM_PATH = "system_path"
    NETWORK_VOLUME = "network_volume"
    FERRYWAY = "ferryway"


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
    overview_prefs: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """What the user chose for the Overview (``OverviewPrefs`` of the API); null: the initial
    values."""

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
    """External account of a user (OIDC, phase 3). ``provider``: SHA-256 (hex) of the issuer."""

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


class OidcProvider(Entity):
    """The provider of the OIDC sign-in; at most one row."""

    __tablename__ = "oidc_providers"

    name: Mapped[str] = mapped_column(String(64))
    issuer: Mapped[str] = mapped_column(String(512))
    client_id: Mapped[str] = mapped_column(String(255))
    client_secret: Mapped[bytes] = mapped_column(LargeBinary)  # encrypted
    ca_pem: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    create_users: Mapped[bool] = mapped_column(Boolean, default=True)
    """The first sign-in of an unknown external account creates its user."""


class ApiToken(Entity):
    """Read-only token for scripts. Only the SHA-256 (hex) of the token is stored."""

    __tablename__ = "api_tokens"

    user_id: Mapped[UUID] = _user_fk()
    """Who created it: the token stops when this user is disabled."""
    name: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime | None]
    last_used_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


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
    remote: Mapped[bool | None] = mapped_column(Boolean)
    """Enrolled with the public address (:mod:`ferryway_central.nodes.address`)."""
    upload_limit_mbit: Mapped[int | None] = mapped_column(Integer)
    """The most its backups send, in megabits per second; None: no limit."""
    clock_skew_ms: Mapped[int | None] = mapped_column(BigInteger)
    docker_reachable: Mapped[bool | None] = mapped_column(Boolean)
    docker_error: Mapped[str | None] = mapped_column(String(512))
    # Portainer environment of the node, matched by Docker engine ID (stage 4). No foreign key
    # and no check constraint: adding them would rebuild the table on SQLite, and dropping the
    # old table with foreign keys on would cascade to the certificates. Removing an instance
    # unlinks its nodes in code (:mod:`ferryway_central.portainer.instances`).
    portainer_instance_id: Mapped[UUID | None]
    portainer_endpoint_id: Mapped[int | None] = mapped_column(Integer)
    portainer_match: Mapped[str | None] = mapped_column(String(32))
    """A :class:`PortainerMatch` value, or None when not compared: no instance registered (or
    the node's instance was just removed), or a node not matched yet."""
    # --- phase 2 (migration), revision ``stack_migrations`` ---
    agent_operation_types: Mapped[list[str] | None] = mapped_column(JSON)
    """Operation types the agent announced in ``Hello.operation_types``; None from an agent
    that does not announce them (older than phase 2)."""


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
    # Set when the agent is installed through Portainer (stage 4); no foreign key (see Node).
    portainer_instance_id: Mapped[UUID | None]
    portainer_endpoint_id: Mapped[int | None] = mapped_column(Integer)
    remote: Mapped[bool | None] = mapped_column(Boolean)


# --- stage 4: Portainer, operations, inventory, stacks, definitions ------------------------


class PortainerInstance(Entity):
    """A registered Portainer instance. ``api_key`` is encrypted. TLS trust: system CAs
    (both PEM columns empty), the administrator's own CA (``ca_pem``, host name checked) or
    the certificate Portainer presented (``pinned_cert_pem``, the only trust anchor, host name
    not checked); at most one of the two is set."""

    __tablename__ = "portainer_instances"
    __table_args__ = (
        CheckConstraint("pinned_cert_pem IS NULL OR ca_pem IS NULL", name="one_trust_anchor"),
    )

    name: Mapped[str] = mapped_column(String(64), unique=True)
    url: Mapped[str] = mapped_column(String(512))
    api_key: Mapped[bytes] = mapped_column(LargeBinary)  # encrypted
    pinned_cert_pem: Mapped[str | None] = mapped_column(Text)
    ca_pem: Mapped[str | None] = mapped_column(Text)
    allow_http: Mapped[bool] = mapped_column(Boolean, default=False)
    version: Mapped[str | None] = mapped_column(String(64))
    last_ok_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(512))


class Operation(Entity):
    """An operation sent to an agent. ``id`` is also the wire id. ``params`` holds what the
    central needs to resend or check the answer (never secrets); ``detail`` is safe text.

    Stage 4 uses the minimal form (fast reads). Stage 6 adds the long-operation columns (all
    nullable, revision ``0005``): ``pending`` is the specification's "waiting" state; for a
    long operation ``deadline_at`` is the queue deadline while it waits and the delivery
    deadline once sent; ``finished_at`` is set only by a final state (never by ``unknown``,
    whose start is ``unknown_since``). ``result`` is the safe summary of the agent's result
    (no secrets, no definition text)."""

    __tablename__ = "operations"
    __table_args__ = (CheckConstraint(_in("status", OperationStatus), name="status"),)

    type: Mapped[str] = mapped_column(String(32))
    node_id: Mapped[UUID] = mapped_column(
        ForeignKey("nodes.id", ondelete="CASCADE"), index=True, nullable=True
    )
    """Null only for the operations the central runs itself (stage 9 ``maintenance``,
    ``forget``, ``prune``, ``check``): they never go to an agent, and every agent-side path
    selects its operations by type, so its code keeps a non-null type."""
    stack_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("stacks.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), default=OperationStatus.PENDING.value)
    requested_by: Mapped[str] = mapped_column(String(64))  # user id or "system"
    params: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    deadline_at: Mapped[datetime]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    detail: Mapped[str | None] = mapped_column(String(512))
    # --- stage 6 (long operations) ---
    failure_reason: Mapped[str | None] = mapped_column(String(64))
    warnings: Mapped[int | None] = mapped_column(Integer)
    retry_of: Mapped[UUID | None]
    schedule_id: Mapped[UUID | None]
    repository_id: Mapped[UUID | None] = mapped_column(ForeignKey("repositories.id"))
    """The stack's repository (stage 5) once a long operation is dispatched. No ``ON DELETE``
    (SQLite cannot reflect the option of a key added by ``ADD COLUMN``, revision 0005): the
    only delete of a repository, with its emptied destination, sets it to null first."""
    copy_kind: Mapped[str | None] = mapped_column(String(16))
    sent_at: Mapped[datetime | None]
    unknown_since: Mapped[datetime | None]
    unknown_alerted_at: Mapped[datetime | None]
    cancel_requested_at: Mapped[datetime | None]
    closed_by: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # --- stage 9 (maintenance), revision 0010; parent_id is shared with stage 10 ---
    parent_id: Mapped[UUID | None] = mapped_column(index=True)
    """The parent operation whose locks a child runs under (stage 9 window job, stage 10
    restore)."""
    maintenance_pass_id: Mapped[UUID | None]
    # --- stage 10 (restore), revision 0011 ---
    restore_id: Mapped[UUID | None] = mapped_column(index=True)
    """The restore plan of a preflight check or of a child."""
    # --- phase 2 (migration), revision ``stack_migrations`` ---
    migration_id: Mapped[UUID | None] = mapped_column(index=True)
    """The migration of a stretch (parent), of its children and of its checks."""


class NodeInventory(Entity):
    """The latest assembled inventory of a node (no secrets by construction: the agent sends
    no labels other than Compose's, no environment and no volume options)."""

    __tablename__ = "node_inventories"

    node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), unique=True)
    inventory_id: Mapped[str] = mapped_column(String(64))
    taken_at: Mapped[datetime | None]
    received_at: Mapped[datetime]
    content: Mapped[dict[str, Any]] = mapped_column(JSON)
    docker_root_dir: Mapped[str | None] = mapped_column(String(1024))
    image_store: Mapped[str | None] = mapped_column(String(64))
    api_version: Mapped[str | None] = mapped_column(String(16))
    excluded_ferryway_containers: Mapped[int] = mapped_column(Integer, default=0)


class Stack(Entity):
    """A backup unit: a Compose project (``compose``/``portainer``) or a standalone container
    (``container``). ``id`` is stable (it survives a migration to another node). ``key`` is
    ``compose:<project>`` or ``container:<name>``, unique per node among stacks that are not
    deleted. Stacks are never deleted automatically: absent ones become ``missing``."""

    __tablename__ = "stacks"
    __table_args__ = (
        CheckConstraint(_in("kind", StackKind), name="kind"),
        CheckConstraint(_in("status", StackStatus), name="status"),
        CheckConstraint(_in("definition_source", DefinitionSource), name="definition_source"),
        CheckConstraint(_in("definition_drift", DefinitionDrift), name="definition_drift"),
        Index(
            "uq_stacks_node_key_live",
            "node_id",
            "key",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    node_id: Mapped[UUID] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(512))
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default=StackStatus.PRESENT.value)
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    portainer_instance_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("portainer_instances.id", ondelete="SET NULL")
    )
    portainer_stack_id: Mapped[int | None] = mapped_column(Integer)
    definition_source: Mapped[str | None] = mapped_column(String(16))
    definition_drift: Mapped[str | None] = mapped_column(String(16))
    definition_flags: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    definition_read_at: Mapped[datetime | None]
    definition_signature: Mapped[str | None] = mapped_column(String(64))
    """SHA-256 of the sorted ``(service, config_hash)`` pairs (Compose) or of the container
    ``(ID, name)`` (standalone) at the last successful definition read."""
    definition_attempt_at: Mapped[datetime | None]
    """When the last definition read was requested."""
    definition_attempt_signature: Mapped[str | None] = mapped_column(String(64))
    definition_failed_reads: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    """Reads requested since the last successful one (reset to 0 on success)."""
    has_database_detected: Mapped[bool] = mapped_column(Boolean, default=True)
    has_database_override: Mapped[bool | None] = mapped_column(Boolean)
    max_downtime_minutes: Mapped[int] = mapped_column(Integer, default=30)
    health_timeout_minutes: Mapped[int] = mapped_column(Integer, default=5)
    full_check: Mapped[bool] = mapped_column(Boolean, default=False)
    """Safety option: every file is read again while the stack is stopped, not only the ones
    touched since the last copy."""
    deleted_at: Mapped[datetime | None]

    @property
    def has_database(self) -> bool:
        """Effective flag: the user's override, else the detected value."""
        if self.has_database_override is not None:
            return self.has_database_override
        return self.has_database_detected


class Component(Entity):
    """A container, volume, bind folder, network or image of a stack. ``key``: container
    name, volume name, cleaned host path, network name, image reference (or ID). Effective
    ``included``: locked -> false; else the override; else true."""

    __tablename__ = "components"
    __table_args__ = (
        CheckConstraint(_in("kind", ComponentKind), name="kind"),
        CheckConstraint(_in("locked_reason", LockedReason), name="locked_reason"),
        UniqueConstraint("stack_id", "kind", "key"),
    )

    CHOOSABLE: ClassVar[tuple[str, ...]] = (
        ComponentKind.VOLUME.value,
        ComponentKind.BIND.value,
        ComponentKind.IMAGE.value,
    )
    """Kinds with an include/exclude choice (owner decision of 10 Dec)."""

    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    key: Mapped[str] = mapped_column(String(1024))
    docker_id: Mapped[str | None] = mapped_column(String(128))
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    present: Mapped[bool] = mapped_column(Boolean, default=True)
    first_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    included_override: Mapped[bool | None] = mapped_column(Boolean)
    locked_reason: Mapped[str | None] = mapped_column(String(32))

    @property
    def included(self) -> bool:
        if self.locked_reason is not None:
            return False
        if self.included_override is not None:
            return self.included_override
        return True


class DefinitionVersion(Entity):
    """A saved definition of a stack. ``content`` is the encrypted bundle (canonical JSON);
    ``content_hmac`` its HMAC-SHA256 (hex) with the definition key. A row is written only when
    the HMAC differs from the stack's latest version."""

    __tablename__ = "definition_versions"
    __table_args__ = (
        CheckConstraint(_in("source", DefinitionSource), name="source"),
        CheckConstraint(_in("drift", DefinitionDrift), name="drift"),
        UniqueConstraint("stack_id", "version"),
    )

    stack_id: Mapped[UUID] = mapped_column(ForeignKey("stacks.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16))
    content: Mapped[bytes] = mapped_column(LargeBinary)  # encrypted
    content_hmac: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    drift: Mapped[str | None] = mapped_column(String(16))
    compose_version: Mapped[str | None] = mapped_column(String(64))
    operation_id: Mapped[UUID | None]


# Stage 6 models live in their own modules; importing them here registers their tables on
# ``Base.metadata`` for migrations and for every user of this module.
from ferryway_central.db import (  # noqa: E402
    models_operations,  # noqa: F401
    models_restoretest,  # noqa: F401
    models_seconds,  # noqa: F401
)
