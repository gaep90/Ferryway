"""Enrolment of a node with a one-time token.

The administrator creates a token for a node name (:func:`create_token`): 32 random bytes in
base64url, valid :attr:`EnrollmentToken.TTL` (15 minutes) and once; only its SHA-256 is stored.
A new token for a name ends the earlier unused ones for that name.
The agent presents it with a CSR (:func:`enroll`): in the caller's transaction the token is
burnt, the node created and its client certificate issued. A refused attempt raises
:class:`EnrollmentRefusedError` with an internal reason for the audit log; the agent only ever
gets a generic answer. The caller rolls back and then burns the token with :func:`burn`.
"""

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import (
    Certificate,
    CertificateStatus,
    EnrollmentToken,
    Node,
    NodeStatus,
)
from ferryway_central.nodes.errors import NodeError
from ferryway_central.security import pki

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TOKEN_BYTES = 32


def check_name(name: str) -> str:
    """A node name: 1-64 characters, letters, digits, '.', '_' and '-', starting with a letter
    or a digit."""
    if not NAME_RE.match(name):
        raise NodeError(
            "the node name must be 1-64 characters: letters, digits, '.', '_' and '-', "
            "starting with a letter or a digit",
            status=422,
            code="name_invalid",
        )
    return name


def hash_token(token: str) -> str:
    """Stored form of a token: SHA-256, lower-case hex."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def name_in_use(db: AsyncSession, name: str) -> bool:
    """True when a node that is not deleted has ``name`` (names are compared exactly)."""
    node = await db.scalar(
        select(Node.id).where(Node.name == name, Node.deleted_at.is_(None)).limit(1)
    )
    return node is not None


async def expire_pending(db: AsyncSession, name: str, now: datetime) -> int:
    """End the still usable tokens for ``name`` (a new enrolment replaces them); returns how
    many there were (flushes; caller commits)."""
    result = await db.execute(
        update(EnrollmentToken)
        .where(
            EnrollmentToken.name == name,
            EnrollmentToken.used_at.is_(None),
            EnrollmentToken.expires_at > now,
        )
        .values(expires_at=now)
        .execution_options(synchronize_session=False)
    )
    return _count(result)


@dataclass(frozen=True, repr=False)
class NewToken:
    """A created token. ``token`` is shown once to the administrator and never stored."""

    token: str
    row: EnrollmentToken
    replaced: int = 0
    """Earlier unused tokens for the same name that this one ended."""

    def __repr__(self) -> str:
        return f"NewToken(name={self.row.name!r}, expires_at={self.row.expires_at})"


async def create_token(
    db: AsyncSession, *, name: str, created_by: UUID | None, now: datetime, remote: bool = False
) -> NewToken:
    """New enrolment token for a node called ``name`` (flushes; the caller commits). A node
    with that name refuses it; an earlier unused token for the name stops working (the
    administrator may have closed the dialog before running its command)."""
    check_name(name)
    if await name_in_use(db, name):
        raise NodeError("a node already uses this name", status=409, code="name_taken")
    replaced = await expire_pending(db, name, now)
    token = secrets.token_urlsafe(TOKEN_BYTES)
    row = EnrollmentToken(
        name=name,
        token_hash=hash_token(token),
        created_by=created_by,
        expires_at=now + EnrollmentToken.TTL,
        remote=remote or None,
    )
    db.add(row)
    await db.flush()
    return NewToken(token=token, row=row, replaced=replaced)


async def expire_token(db: AsyncSession, token_id: UUID, now: datetime) -> None:
    """End an unused token now (an installation through Portainer failed; caller commits)."""
    await db.execute(
        update(EnrollmentToken)
        .where(EnrollmentToken.id == token_id, EnrollmentToken.used_at.is_(None))
        .values(expires_at=now)
    )


@dataclass(frozen=True)
class AgentInfo:
    """What the agent reports about itself at enrolment."""

    node_name: str
    agent_version: str
    docker_version: str
    docker_engine_id: str
    architecture: str


class EnrollmentRefusedError(Exception):
    """Enrolment refused. ``reason`` is for the audit log only; ``token_id`` is the token that
    was presented, if it exists."""

    def __init__(self, reason: str, token_id: UUID | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.token_id = token_id


@dataclass(frozen=True, repr=False)
class Enrolled:
    node: Node
    certificate: pki.IssuedCertificate
    token_name: str

    def __repr__(self) -> str:
        return f"Enrolled(node={self.node.id})"


def _count(result: object) -> int:
    assert isinstance(result, CursorResult)
    return int(result.rowcount)


async def burn(db: AsyncSession, token_id: UUID, now: datetime) -> None:
    """Mark the token used if it is not yet (caller commits)."""
    await db.execute(
        update(EnrollmentToken)
        .where(EnrollmentToken.id == token_id, EnrollmentToken.used_at.is_(None))
        .values(used_at=now)
    )


async def enroll(
    db: AsyncSession,
    *,
    ca: pki.CaMaterial,
    token: str,
    csr_pem: str,
    info: AgentInfo,
    lifetime: timedelta,
    now: datetime,
) -> Enrolled:
    """Burn ``token``, create the node and issue its certificate (flushes; caller commits).

    The token is marked used with a conditional update, so two concurrent attempts with the
    same token cannot both succeed (on PostgreSQL as on SQLite).
    """
    row = await db.scalar(
        select(EnrollmentToken).where(EnrollmentToken.token_hash == hash_token(token))
    )
    if row is None:
        raise EnrollmentRefusedError("token_unknown")
    taken = await db.execute(
        update(EnrollmentToken)
        .where(EnrollmentToken.id == row.id, EnrollmentToken.used_at.is_(None))
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    if _count(taken) != 1:
        raise EnrollmentRefusedError("token_used", row.id)
    if row.expires_at <= now:
        raise EnrollmentRefusedError("token_expired", row.id)
    live = await db.scalar(
        select(Node.id).where(Node.name == row.name, Node.deleted_at.is_(None)).limit(1)
    )
    if live is not None:
        raise EnrollmentRefusedError("name_taken", row.id)
    node = Node(
        name=row.name,
        status=NodeStatus.ACTIVE.value,
        agent_version=info.agent_version or None,
        docker_version=info.docker_version or None,
        docker_engine_id=info.docker_engine_id or None,
        architecture=info.architecture or None,
        connected=False,
        remote=row.remote,
        created_at=now,
    )
    # Installed through Portainer or not, the node is linked to an environment only by the
    # Portainer matching, when the engine ID of its Hello equals the environment's (design,
    # agent installation step 6): the token can be read in the container's environment until
    # used, so a node enrolled with it elsewhere must not inherit the link.
    try:
        issued = pki.issue_client_cert(ca, csr_pem, node.id, now=now, validity=lifetime)
    except pki.CertificateError:
        raise EnrollmentRefusedError("csr_invalid", row.id) from None
    db.add(node)
    await db.flush()
    db.add(
        Certificate(
            node_id=node.id,
            serial=issued.serial_hex,
            fingerprint_sha256=issued.fingerprint,
            not_before=issued.not_before,
            not_after=issued.not_after,
            status=CertificateStatus.ACTIVE.value,
            created_at=now,
        )
    )
    row.node_id = node.id
    await db.flush()
    return Enrolled(node=node, certificate=issued, token_name=row.name)
