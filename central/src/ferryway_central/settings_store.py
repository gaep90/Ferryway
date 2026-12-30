"""Typed key/value settings stored in the ``settings`` table.

Declare each setting once as a :class:`SettingDef` (key, type, default) and read or write it
with :func:`get` / :func:`set_value`. Values are validated with pydantic on both paths and stored
as JSON. A missing row means the default. Never store secrets here (values are not encrypted).
"""

import os
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.models import Setting


class SettingValueError(ValueError):
    """A value does not match the declared type of the setting."""


@dataclass(frozen=True)
class SettingDef[T]:
    """Declaration of a setting. ``type_`` is any type pydantic can validate."""

    key: str
    type_: Any
    default: T

    def validate(self, value: object) -> T:
        try:
            result: T = TypeAdapter(self.type_).validate_python(value)
        except ValidationError:
            raise SettingValueError(f"invalid value for setting {self.key}") from None
        return result

    def dump(self, value: T) -> Any:
        return TypeAdapter(self.type_).dump_python(value, mode="json")


# --- declarations used by the foundation -------------------------------------------------

AUDIT_RETENTION_DAYS = SettingDef[int]("retention.audit_days", int, 365)
"""Audit entries older than this are purged."""

AUTH_EXPIRED_RETENTION_DAYS = SettingDef[int]("retention.expired_auth_days", int, 1)
"""Expired or revoked sessions and expired MFA challenges are purged this long after expiry."""

SETUP_COMPLETED = SettingDef[bool]("setup.completed", bool, False)
"""Set by the setup wizard's final step. Once true, a missing master key file is fatal."""

# --- globals written by the setup wizard -------------------------------------------------

AGENT_HOST = SettingDef[str | None]("agent.host", str | None, None)
"""Host name or IP address agents use to reach the central's agent port."""

AGENT_PORT = SettingDef[int | None]("agent.port", int | None, None)
"""Agent port as reached by agents (may differ from the listening port behind NAT)."""

TIMEZONE = SettingDef[str]("general.timezone", str, "UTC")
"""IANA time zone used for schedules and display defaults."""

LANGUAGE = SettingDef[str]("general.language", str, "en")
"""Default language (new users, notifications)."""

# --- nodes and certificates ---------------------------------------------------------------

CERT_LIFETIME_MIN_SECONDS = 120
CERT_LIFETIME_MAX_SECONDS = 90 * 86400
"""Node certificates last 90 days (specification, decided 10 Dec): the setting can only
shorten them, which is meant for tests."""

NODE_CERT_LIFETIME_SECONDS = SettingDef[int](
    "nodes.cert_lifetime_seconds",
    Annotated[int, Field(ge=CERT_LIFETIME_MIN_SECONDS, le=CERT_LIFETIME_MAX_SECONDS)],
    90 * 86400,
)
"""Lifetime of the node client certificates issued from now on (enrolment and renewal).
Agents renew at two thirds of it. At most 90 days; short values are for tests only."""

AGENT_AUTO_UPDATE = SettingDef[bool]("nodes.agent_auto_update", bool, True)
"""Agents older than the central update by themselves (owner decision of 29 Dec)."""

AGENT_IMAGE = SettingDef[str](
    "nodes.agent_image",
    Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")],
    os.environ.get("FERRYWAY_AGENT_IMAGE") or "ferryway-agent:dev",
)
"""Agent container image used in the enrolment command. A published central proposes the agent
of its own version (docs/dev/publishing-images.md)."""

# --- stacks -------------------------------------------------------------------------------

DATABASE_IMAGES_EXTRA = SettingDef[list[str]](
    "stacks.database_images_extra",
    list[Annotated[str, Field(min_length=1, max_length=255)]],
    [],
)
"""Image names added to the built-in database list
(:data:`ferryway_central.stacks.database.DATABASE_IMAGES`)."""


async def get[T](session: AsyncSession, definition: SettingDef[T]) -> T:
    """Current value of ``definition`` (its default when unset)."""
    row = await session.get(Setting, definition.key)
    if row is None:
        return definition.default
    return definition.validate(row.value)


async def set_value[T](session: AsyncSession, definition: SettingDef[T], value: T) -> None:
    """Validate and store ``value`` (flushes; the caller commits)."""
    stored = definition.dump(definition.validate(value))
    row = await session.get(Setting, definition.key)
    if row is None:
        session.add(Setting(key=definition.key, value=stored, updated_at=utcnow()))
    else:
        row.value = stored
        row.updated_at = utcnow()
    await session.flush()


async def reset(session: AsyncSession, definition: SettingDef[Any]) -> None:
    """Remove the stored value so the default applies again."""
    await session.execute(delete(Setting).where(Setting.key == definition.key))


async def repository_url(session: AsyncSession, destination_id: UUID, repository_id: UUID) -> str:
    """The restic address of a repository, as a node reaches it."""
    host = await get(session, AGENT_HOST)
    port = await get(session, AGENT_PORT)
    authority = host or "localhost"
    if ":" in authority and not authority.startswith("["):
        authority = f"[{authority}]"
    if port and port != 443:
        authority = f"{authority}:{port}"
    return f"rest:https://{authority}/repo/{destination_id}/{repository_id}/"
