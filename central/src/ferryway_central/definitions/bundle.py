"""The definition bundle and its versions.

Bundle (canonical JSON: keys sorted, compact, UTF-8)::

    {"format": 1,
     "compose": {"working_dir", "config_files", "environment_file", "missing_files",
                 "files": [{"path", "role", "content_b64"}]} | null,
     "portainer": {"stack_id", "name", "type", "entry_point", "env": [{"name", "value"}],
                   "additional_files", "git", "file"} | null,
     "docker": <Docker description> | null}

Only the bundle is encrypted and fed to the HMAC (key ``ferryway/v1/definition-hmac``).
Source, drift, Compose version, mtimes and read time live outside it, so an agent upgrade or a
``touch`` never creates a version. A version row is written only when the HMAC differs from the
stack's latest version.
"""

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import DefinitionVersion, Stack
from ferryway_central.security import crypto
from ferryway_central.security.keys import KeySet

FORMAT = 1


def canonical(bundle: dict[str, Any]) -> bytes:
    return json.dumps(bundle, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def content_hmac(key: bytes, data: bytes) -> str:
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def make(
    compose: dict[str, Any] | None, portainer: dict[str, Any] | None, docker: Any
) -> dict[str, Any]:
    return {"format": FORMAT, "compose": compose, "portainer": portainer, "docker": docker}


def file_entry(path: str, role: str, content: bytes) -> dict[str, Any]:
    return {"path": path, "role": role, "content_b64": base64.b64encode(content).decode("ascii")}


def file_content(entry: dict[str, Any]) -> bytes:
    return base64.b64decode(entry.get("content_b64") or "")


async def latest(db: AsyncSession, stack_id: UUID) -> DefinitionVersion | None:
    return await db.scalar(
        select(DefinitionVersion)
        .where(DefinitionVersion.stack_id == stack_id)
        .order_by(DefinitionVersion.version.desc())
        .limit(1)
    )


async def get_version(db: AsyncSession, stack_id: UUID, version: int) -> DefinitionVersion | None:
    return await db.scalar(
        select(DefinitionVersion).where(
            DefinitionVersion.stack_id == stack_id, DefinitionVersion.version == version
        )
    )


def decrypt(keys: KeySet, row: DefinitionVersion) -> dict[str, Any]:
    data = json.loads(crypto.unseal(keys.db_secrets, row, "content"))
    if not isinstance(data, dict):
        raise crypto.DecryptionError("unexpected definition content")
    return data


@dataclass(frozen=True)
class Saved:
    row: DefinitionVersion
    created: bool


async def save(
    db: AsyncSession,
    keys: KeySet,
    stack: Stack,
    bundle: dict[str, Any],
    *,
    source: str,
    drift: str | None,
    compose_version: str | None,
    operation_id: UUID | None,
    now: datetime,
) -> Saved | None:
    """Store ``bundle`` as a new version unless the latest one has the same HMAC (flushes;
    the caller commits). None when the stack has no version and the bundle is empty."""
    data = canonical(bundle)
    digest = content_hmac(keys.definition_hmac, data)
    last = await latest(db, stack.id)
    if last is not None and hmac.compare_digest(last.content_hmac, digest):
        return Saved(last, created=False)
    if (
        last is None
        and bundle.get("compose") is None
        and bundle.get("portainer") is None
        and bundle.get("docker") is None
    ):
        return None
    number = (
        await db.scalar(
            select(func.max(DefinitionVersion.version)).where(
                DefinitionVersion.stack_id == stack.id
            )
        )
        or 0
    ) + 1
    row = DefinitionVersion(
        stack_id=stack.id,
        version=number,
        source=source,
        content_hmac=digest,
        size_bytes=len(data),
        drift=drift,
        compose_version=(compose_version or None) and compose_version[:64],
        operation_id=operation_id,
        created_at=now,
    )
    crypto.seal(keys.db_secrets, row, "content", data)
    db.add(row)
    await db.flush()
    return Saved(row, created=True)
