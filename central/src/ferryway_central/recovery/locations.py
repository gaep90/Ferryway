"""Destination access and repository locations for the catalog and the recovery probe.

A destination is reached through a *kind* (``local``, and the stage 5 kinds once registered
with :func:`register_destination_kind`). A kind turns a :class:`DestinationAccess` (the stage 5
destination form: kind, plain params, secrets, root folder) into the restic location of a
sub-folder of the destination root, and lists the sub-folders of a folder. Layout on a
destination root (stage 5): ``repos/<repository-uuid>/`` for stacks, ``catalog/`` for the
catalog repository, ``portainer/<instance-uuid>/`` for the configuration of a Portainer instance
(phase 2; like ``catalog/``, no node can reach it).

The destinations of a running central come from a provider set with
:func:`set_destinations_provider` (stage 5: its enabled destinations, secrets decrypted); the
catalog targets are derived from them, one per destination. Until a provider is set there is no
target and no copy is written.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.recovery.restic import RepositoryLocation
from ferryway_central.security.keys import KeySet

CATALOG_FOLDER = "catalog"
REPOS_FOLDER = "repos"
PORTAINER_FOLDER = "portainer"
DEFAULT_ROOT = "ferryway"

_UUID_DIR_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class LocationError(Exception):
    """A destination cannot be used. ``code`` is a stable machine code; the message never
    contains a secret."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, repr=False)
class DestinationAccess:
    """How to reach a destination. ``secrets`` are never logged or shown."""

    kind: str
    params: Mapping[str, Any] = field(default_factory=dict)
    secrets: Mapping[str, str] = field(default_factory=dict)
    root: str = DEFAULT_ROOT
    destination_id: str | None = None
    """The destination's id in the catalog, when known (stage 5 provider)."""
    label: str = ""

    def __repr__(self) -> str:
        return f"DestinationAccess({self.kind!r})"

    def describe(self) -> str:
        return self.label or self.kind


class DestinationKind(Protocol):
    def location(self, access: DestinationAccess, folder: str) -> RepositoryLocation:
        """restic location of ``<root>/<folder>`` on the destination."""
        ...

    async def list_folders(self, access: DestinationAccess, folder: str) -> list[str] | None:
        """Names of the sub-folders of ``<root>/<folder>``; None when the folder does not
        exist."""
        ...


def check_root(root: str) -> str:
    """A relative folder inside the destination, without ``..``."""
    root = root.strip().strip("/")
    parts = PurePosixPath(root).parts if root else ()
    if not parts or any(p in ("", ".", "..") for p in parts) or "\\" in root:
        raise LocationError(
            "the root folder must be a relative path inside the destination, such as ferryway",
            code="destination_invalid",
        )
    return "/".join(parts)


class LocalKind:
    """A folder mounted in the central container (``params.path``, absolute)."""

    def _base(self, access: DestinationAccess) -> Path:
        raw = access.params.get("path")
        if not isinstance(raw, str) or not raw.startswith("/") or ".." in Path(raw).parts:
            raise LocationError(
                "the folder must be an absolute path inside the central container",
                code="destination_invalid",
            )
        return Path(raw) / check_root(access.root)

    def location(self, access: DestinationAccess, folder: str) -> RepositoryLocation:
        path = self._base(access) / folder
        return RepositoryLocation(repository=str(path), label=f"local:{path}")

    async def list_folders(self, access: DestinationAccess, folder: str) -> list[str] | None:
        path = self._base(access) / folder

        def scan() -> list[str] | None:
            if not path.is_dir():
                return None
            return sorted(p.name for p in path.iterdir() if p.is_dir())

        return await asyncio.to_thread(scan)


_KINDS: dict[str, DestinationKind] = {"local": LocalKind()}


def register_destination_kind(name: str, kind: DestinationKind) -> None:
    """Make a destination kind usable by the catalog copy and the restore wizard (stage 5)."""
    _KINDS[name] = kind


def kinds() -> list[str]:
    return sorted(_KINDS)


def kind_of(access: DestinationAccess) -> DestinationKind:
    kind = _KINDS.get(access.kind)
    if kind is None:
        raise LocationError(
            f"destinations of kind {access.kind!r} cannot be opened by this version",
            code="kind_unsupported",
        )
    return kind


def catalog_location(access: DestinationAccess) -> RepositoryLocation:
    return kind_of(access).location(access, CATALOG_FOLDER)


def repository_location(access: DestinationAccess, repository_id: str) -> RepositoryLocation:
    return kind_of(access).location(access, f"{REPOS_FOLDER}/{repository_id}")


def portainer_location(access: DestinationAccess, instance_id: str) -> RepositoryLocation:
    return kind_of(access).location(access, f"{PORTAINER_FOLDER}/{instance_id}")


async def repository_folders(access: DestinationAccess) -> list[str] | None:
    """Repository folders (UUID names) under ``<root>/repos``; None when there is none."""
    names = await kind_of(access).list_folders(access, REPOS_FOLDER)
    if names is None:
        return None
    return [n for n in names if _UUID_DIR_RE.match(n)]


# --- catalog targets ---------------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class CatalogTarget:
    """One catalog repository: ``key`` is stable (the destination id), ``label`` safe.
    ``location`` is None when the destination cannot be used (``error`` says why): the copy
    records it as a failed target instead of stopping the other targets."""

    key: str
    label: str
    location: RepositoryLocation | None
    error: LocationError | None = None

    def __repr__(self) -> str:
        return f"CatalogTarget({self.key!r})"


DestinationsProvider = Callable[[AsyncSession, KeySet], Awaitable[list[DestinationAccess]]]


async def _no_destinations(_session: AsyncSession, _keys: KeySet) -> list[DestinationAccess]:
    return []


_destinations_provider: DestinationsProvider = _no_destinations


def set_destinations_provider(provider: DestinationsProvider | None) -> None:
    """Where the destinations of the running central come from (stage 5: its enabled
    destinations, secrets decrypted). None restores the default (no destination)."""
    global _destinations_provider
    _destinations_provider = provider or _no_destinations


async def destinations(session: AsyncSession, keys: KeySet) -> list[DestinationAccess]:
    return await _destinations_provider(session, keys)


async def catalog_targets(session: AsyncSession, keys: KeySet) -> list[CatalogTarget]:
    """The catalog repository of every destination whose kind is known; a destination with
    invalid parameters gives a target with ``error`` set."""
    targets: list[CatalogTarget] = []
    for access in await destinations(session, keys):
        if access.kind not in _KINDS:
            continue
        key = access.destination_id or access.describe()
        try:
            targets.append(CatalogTarget(key, access.describe(), catalog_location(access)))
        except LocationError as err:
            targets.append(CatalogTarget(key, access.describe(), None, err))
    return targets
