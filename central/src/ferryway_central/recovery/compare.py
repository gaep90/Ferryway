"""Comparison of the catalog with the repositories on the destinations.

After a restore (and on request) the central compares what the catalog expects with what the
destinations hold and lists the differences:

- ``repository_missing``: the catalog knows a repository, its destination was checked, the
  repository folder is not there;
- ``repository_unreadable``: the folder is there but does not open with the password derived
  from the master key (or restic failed on it);
- ``repository_unknown``: a repository folder the catalog does not know;
- ``snapshot_missing`` / ``snapshot_unknown``: snapshot ids the catalog records but the
  repository lacks, or the other way round (copies made after the last catalog copy);
- ``destination_not_checked``: repositories on a destination that could not be reached or
  opened by this version; they are never reported as missing.

What the catalog expects comes from providers registered with
:func:`register_expected_provider` (stage 5: repositories; stage 6: copies). Without a provider
the catalog side is "not checked" and the report only lists what the destinations hold.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import clock, settings_store
from ferryway_central.recovery import locations
from ferryway_central.recovery.locations import DestinationAccess, LocationError
from ferryway_central.recovery.restic import (
    RepositoryNotFoundError,
    Restic,
    ResticError,
    WrongPasswordError,
)
from ferryway_central.security.keys import KeySet
from ferryway_central.settings_store import SettingDef

log = logging.getLogger(__name__)

PROBE_CONCURRENCY = 4
_LIST_LIMIT = 20

REPORT = SettingDef[dict[str, Any] | None]("recovery.report", dict[str, Any] | None, None)
"""The last comparison report (not exported with the catalog)."""


@dataclass(frozen=True)
class ExpectedRepository:
    """A repository the catalog knows. ``snapshot_ids`` is None when the catalog side of the
    copies is not known (no copies provider)."""

    id: str
    destination_id: str | None
    snapshot_ids: frozenset[str] | None = None


@dataclass(frozen=True)
class FoundRepository:
    id: str
    status: str  # "ok" | "wrong_password" | "error"
    snapshot_ids: frozenset[str] | None = None
    message: str | None = None


@dataclass
class DestinationProbe:
    """What one destination holds. ``checked`` is False when it could not be listed."""

    key: str | None
    label: str
    checked: bool
    repositories: list[FoundRepository] = field(default_factory=list)
    message: str | None = None


@dataclass(frozen=True)
class Difference:
    kind: str
    repository_id: str | None = None
    destination: str | None = None
    count: int | None = None
    examples: tuple[str, ...] = ()
    message: str | None = None


ExpectedProvider = Callable[[AsyncSession], Awaitable[list[ExpectedRepository] | None]]
_expected_providers: list[ExpectedProvider] = []


def register_expected_provider(provider: ExpectedProvider) -> None:
    """Add a source of expected repositories (stage 5, stage 6). Providers answering for the
    same repository id are merged (snapshot ids united)."""
    _expected_providers.append(provider)


def unregister_expected_provider(provider: ExpectedProvider) -> None:
    if provider in _expected_providers:
        _expected_providers.remove(provider)


async def expected_repositories(session: AsyncSession) -> list[ExpectedRepository] | None:
    """What the catalog expects, or None when no provider is registered."""
    merged: dict[str, ExpectedRepository] = {}
    answered = False
    for provider in list(_expected_providers):
        found = await provider(session)
        if found is None:
            continue
        answered = True
        for repo in found:
            old = merged.get(repo.id)
            if old is None:
                merged[repo.id] = repo
                continue
            snaps = old.snapshot_ids
            if repo.snapshot_ids is not None:
                snaps = (snaps or frozenset()) | repo.snapshot_ids
            merged[repo.id] = ExpectedRepository(
                repo.id, old.destination_id or repo.destination_id, snaps
            )
    return list(merged.values()) if answered else None


# --- probe -------------------------------------------------------------------------------


async def _probe_repository(
    access: DestinationAccess, repo_id: str, keys: KeySet, binary: str | None
) -> FoundRepository:
    try:
        location = locations.repository_location(access, repo_id)
        restic = Restic(location, keys.repository_password(UUID(repo_id)), binary=binary)
        snaps = await restic.snapshots()
    except WrongPasswordError:
        return FoundRepository(repo_id, "wrong_password")
    except RepositoryNotFoundError:
        return FoundRepository(repo_id, "error", message="not a restic repository")
    except (ResticError, LocationError) as err:
        return FoundRepository(repo_id, "error", message=str(err))
    # The first pass of a backup (stack running) is no copy: no catalog lists it, and the next
    # forget removes it. A migration's hot copy (``fw-copy=precopy``) is one: the catalog has it.
    copies = frozenset(s.id for s in snaps if "fw-kind=hot" not in s.tags)
    return FoundRepository(repo_id, "ok", copies)


async def probe_destination(
    access: DestinationAccess, keys: KeySet, *, binary: str | None = None
) -> DestinationProbe:
    key, label = access.destination_id, access.describe()
    try:
        folders = await locations.repository_folders(access)
    except (LocationError, OSError) as err:
        message = str(err) if isinstance(err, LocationError) else "the folder cannot be read"
        return DestinationProbe(key, label, checked=False, message=message)
    if folders is None:
        return DestinationProbe(key, label, checked=True)
    gate = asyncio.Semaphore(PROBE_CONCURRENCY)

    async def one(repo_id: str) -> FoundRepository:
        async with gate:
            return await _probe_repository(access, repo_id, keys, binary)

    found = await asyncio.gather(*(one(r) for r in folders))
    return DestinationProbe(key, label, checked=True, repositories=list(found))


# --- comparison --------------------------------------------------------------------------


def _examples(ids: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(i[:8] for i in ids)[:_LIST_LIMIT])


def compare(
    expected: Sequence[ExpectedRepository] | None, probes: Sequence[DestinationProbe]
) -> list[Difference]:
    """Pure comparison (see the module docstring)."""
    diffs: list[Difference] = []
    found: dict[str, tuple[DestinationProbe, FoundRepository]] = {}
    for probe in probes:
        if not probe.checked:
            diffs.append(
                Difference(
                    "destination_not_checked", destination=probe.label, message=probe.message
                )
            )
            continue
        for found_repo in probe.repositories:
            found[found_repo.id] = (probe, found_repo)
            if found_repo.status != "ok":
                diffs.append(
                    Difference(
                        "repository_unreadable",
                        repository_id=found_repo.id,
                        destination=probe.label,
                        message=(
                            "wrong password"
                            if found_repo.status == "wrong_password"
                            else found_repo.message
                        ),
                    )
                )
    if expected is None:
        return diffs
    checked_keys = {p.key for p in probes if p.checked and p.key is not None}
    expected_ids = {e.id for e in expected}
    for repo in expected:
        hit = found.get(repo.id)
        if hit is None:
            if repo.destination_id is not None and repo.destination_id in checked_keys:
                diffs.append(Difference("repository_missing", repository_id=repo.id))
            else:  # its destination was not probed: never call it missing
                diffs.append(
                    Difference(
                        "destination_not_checked",
                        repository_id=repo.id,
                        destination=repo.destination_id,
                    )
                )
            continue
        probe, hit_repo = hit
        if hit_repo.status != "ok" or hit_repo.snapshot_ids is None:
            continue
        if repo.snapshot_ids is None:
            continue
        missing = repo.snapshot_ids - hit_repo.snapshot_ids
        unknown = hit_repo.snapshot_ids - repo.snapshot_ids
        if missing:
            diffs.append(
                Difference(
                    "snapshot_missing",
                    repository_id=repo.id,
                    destination=probe.label,
                    count=len(missing),
                    examples=_examples(missing),
                )
            )
        if unknown:
            diffs.append(
                Difference(
                    "snapshot_unknown",
                    repository_id=repo.id,
                    destination=probe.label,
                    count=len(unknown),
                    examples=_examples(unknown),
                )
            )
    for repo_id, (probe, _repo) in sorted(found.items()):
        if repo_id not in expected_ids:
            diffs.append(
                Difference("repository_unknown", repository_id=repo_id, destination=probe.label)
            )
    return diffs


def build_report(
    expected: Sequence[ExpectedRepository] | None,
    probes: Sequence[DestinationProbe],
    *,
    catalog_snapshot: str | None = None,
    catalog_created_at: str | None = None,
) -> dict[str, Any]:
    """The stored and returned report (JSON, no secret)."""
    diffs = compare(expected, probes)
    return {
        "created_at": clock.utcnow().isoformat(),
        "catalog_snapshot": catalog_snapshot,
        "catalog_created_at": catalog_created_at,
        "catalog_checked": expected is not None,
        "expected_repositories": None if expected is None else len(expected),
        "destinations": [
            {
                "label": p.label,
                "checked": p.checked,
                "repositories": len(p.repositories),
                "readable": sum(1 for r in p.repositories if r.status == "ok"),
            }
            for p in probes
        ],
        "differences": [
            {k: (list(v) if isinstance(v, tuple) else v) for k, v in asdict(d).items()}
            for d in diffs
        ],
    }


async def run_comparison(
    session: AsyncSession,
    keys: KeySet,
    accesses: Sequence[DestinationAccess],
    *,
    binary: str | None = None,
    catalog_snapshot: str | None = None,
    catalog_created_at: str | None = None,
) -> dict[str, Any]:
    """Probe ``accesses``, compare with the expected repositories, store and return the
    report. The transaction open in ``session`` is committed before the destinations are read:
    restic can take minutes there, and on SQLite an open transaction keeps every other writer
    out (heartbeats, alerts, checks). The report is written in a new one: the caller commits."""
    expected = await expected_repositories(session)
    await session.commit()
    probes = [await probe_destination(a, keys, binary=binary) for a in accesses]
    report = build_report(
        expected,
        probes,
        catalog_snapshot=catalog_snapshot,
        catalog_created_at=catalog_created_at,
    )
    await settings_store.set_value(session, REPORT, report)
    log.info(
        "catalog comparison: %d destinations, %d differences",
        len(probes),
        len(report["differences"]),
    )
    return report
