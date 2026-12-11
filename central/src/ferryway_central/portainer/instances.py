"""Registered Portainer instances: validation of the settings an administrator enters, and
removal (which unlinks nodes, stacks and pending enrolments)."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import EnrollmentToken, Node, PortainerInstance, Stack, StackKind
from ferryway_central.portainer.client import PortainerError, certificate_info, check_url

NAME_MAX = 64
KEY_MAX = 512


@dataclass(frozen=True, repr=False)
class Settings:
    """Validated settings of an instance; ``api_key`` in clear."""

    name: str
    url: str
    api_key: str
    allow_http: bool
    pinned_cert_pem: str | None
    ca_pem: str | None

    def __repr__(self) -> str:
        return f"Settings(name={self.name!r}, url={self.url!r})"


def validate(
    *,
    name: str,
    url: str,
    api_key: str,
    allow_http: bool,
    pinned_cert_pem: str | None,
    ca_pem: str | None,
) -> Settings:
    name = name.strip()
    if not name or len(name) > NAME_MAX:
        raise PortainerError("the name must be 1-64 characters", code="name_invalid", status=422)
    if not api_key or len(api_key) > KEY_MAX or any(ch.isspace() for ch in api_key):
        raise PortainerError("the API key is not valid", code="api_key_invalid", status=422)
    base = check_url(url, allow_http=allow_http)
    if pinned_cert_pem and ca_pem:
        raise PortainerError(
            "trust either Portainer's certificate or your own CA, not both",
            code="trust_conflict",
            status=422,
        )
    if (pinned_cert_pem or ca_pem) and base.startswith("http://"):
        raise PortainerError(
            "a certificate applies to https:// addresses only", code="trust_conflict", status=422
        )
    pinned = certificate_info(pinned_cert_pem).pem if pinned_cert_pem else None
    ca = certificate_info(ca_pem).pem if ca_pem else None
    return Settings(name, base, api_key, allow_http, pinned, ca)


async def unlink(db: AsyncSession, instance_id: UUID) -> list[UUID]:
    """Forget every link to the instance (caller deletes it and commits). Its nodes are no
    longer compared (``portainer_match`` None) until the next matching with the remaining
    instances, if any. Returns the stacks that were matched to it: they become plain Compose
    projects and should be read again (their definition source changes)."""
    stack_ids = list(
        await db.scalars(select(Stack.id).where(Stack.portainer_instance_id == instance_id))
    )
    await db.execute(
        update(Node)
        .where(Node.portainer_instance_id == instance_id)
        .values(portainer_instance_id=None, portainer_endpoint_id=None, portainer_match=None)
    )
    await db.execute(
        update(Stack)
        .where(Stack.portainer_instance_id == instance_id)
        .values(
            portainer_instance_id=None,
            portainer_stack_id=None,
            kind=StackKind.COMPOSE.value,
            definition_signature=None,
        )
    )
    await db.execute(
        update(EnrollmentToken)
        .where(EnrollmentToken.portainer_instance_id == instance_id)
        .values(portainer_instance_id=None, portainer_endpoint_id=None)
    )
    return stack_ids


def has_name(row: PortainerInstance, typed: str) -> bool:
    return row.name == typed
