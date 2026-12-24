"""A central with one Portainer instance and local destinations, for the tests of the backup of
Portainer's configuration. restic is replaced by :class:`FakeRestic` unless a test asks for the
real one."""

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, Operation, PortainerInstance
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_portainer_backup import PortainerBackup, PortainerBackupTrigger
from ferryway_central.portainer.backup import Limits, PortainerBackups
from ferryway_central.portainer.sync import PortainerSync
from ferryway_central.recovery.locations import DestinationAccess
from ferryway_central.recovery.restic import (
    RepositoryLockedError,
    RepositoryNotFoundError,
    ResticError,
    Snapshot,
)
from ferryway_central.runtime import Runtime
from ferryway_central.security import crypto
from tests.fake_portainer import PORTAINER_KEY, FakePortainer
from tests.recovery_fixtures import keyset, provide_destinations

QUICK = Limits(size=10**7, gap=timedelta(0), again=timedelta(0))


@dataclass
class FakeRepository:
    exists: bool = False
    snapshots: dict[str, bytes] = field(default_factory=dict)
    tags: dict[str, tuple[str, ...]] = field(default_factory=dict)
    locked: bool = False
    failure: ResticError | None = None
    """Raised by every command."""
    pruned: int = 0
    made: int = 0


class FakeRestic:
    """The commands of :class:`ferryway_central.recovery.restic.Restic` the backup uses."""

    def __init__(self, repo: FakeRepository) -> None:
        self.repo = repo

    def _open(self) -> None:
        if self.repo.failure is not None:
            raise self.repo.failure
        if not self.repo.exists:
            raise RepositoryNotFoundError("no repository", exit_code=10)

    async def config(self) -> dict[str, Any]:
        self._open()
        return {}

    async def init(self) -> None:
        self.repo.exists = True
        self.repo.made += 1

    async def backup_file(self, path: Path, *, filename: str, host: str, tags: Any) -> str:
        self._open()
        if self.repo.locked:
            raise RepositoryLockedError("locked", exit_code=11)
        data = path.read_bytes()
        snapshot_id = hashlib.sha256(data + len(self.repo.tags).to_bytes(4, "big")).hexdigest()
        self.repo.snapshots[snapshot_id] = data
        self.repo.tags[snapshot_id] = tuple(tags)
        return snapshot_id

    async def snapshots(self, tag: str) -> list[Snapshot]:
        self._open()
        at = datetime(2026, 12, 1, tzinfo=UTC)
        return [Snapshot(i, at, "ferryway-central", (tag,), ()) for i in self.repo.snapshots]

    async def forget(self, ids: Any) -> None:
        for i in ids:
            del self.repo.snapshots[i]

    async def prune(self) -> None:
        self.repo.pruned += 1

    async def unlock_all(self) -> None:
        self.repo.locked = False

    async def dump_to(self, snapshot_id: str, path: str, to: BinaryIO) -> None:
        self._open()
        to.write(self.repo.snapshots[snapshot_id])


@dataclass
class World:
    runtime: Runtime
    fake: FakePortainer
    service: PortainerBackups
    instance_id: UUID
    destinations: list[UUID]
    accesses: list[DestinationAccess]
    repositories: dict[str, FakeRepository]

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self.runtime.session_factory

    def repository(self, i: int = 0) -> FakeRepository:
        return self.repositories[str(self.destinations[i])]

    async def rows(self, model: Any) -> list[Any]:
        async with self.sessions() as db:
            return list(await db.scalars(select(model).order_by(model.created_at)))

    async def copies(self) -> list[PortainerBackup]:
        return await self.rows(PortainerBackup)

    async def alerts(self) -> list[tuple[str, str]]:
        """``(key, reason)`` of the open ones."""
        async with self.sessions() as db:
            found = await db.scalars(select(Alert).where(Alert.status == "open"))
            return sorted((a.key, str((a.params or {}).get("reason"))) for a in found)

    async def audited(self) -> list[tuple[str, str | None]]:
        async with self.sessions() as db:
            found = await db.scalars(select(AuditEntry).order_by(AuditEntry.at))
            return [(a.action, (a.detail or {}).get("reason")) for a in found]

    async def operation(self, op_id: UUID) -> Operation:
        async with self.sessions() as db:
            op = await db.get(Operation, op_id)
            assert op is not None
            return op

    async def back_up(self, **options: Any) -> Operation:
        """A run asked for by hand, to its end."""
        op_id = await self.service.request(
            self.instance_id, PortainerBackupTrigger.MANUAL, **options
        )
        await self.service.tick()
        await self.service.idle()
        return await self.operation(op_id)


async def make_world(
    engine: AsyncEngine,
    sessions: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    *,
    destinations: int = 1,
    limits: Limits = QUICK,
    restic_binary: str | None = None,
) -> World:
    runtime = Runtime(
        settings=Settings(data_dir=tmp_path / "data", database_url=str(engine.url)),
        engine=engine,
        session_factory=sessions,
        lease=cast(Any, None),
        keys=keyset(),
        setup_completed=True,
    )
    fake = FakePortainer.with_node()
    runtime.portainer = PortainerSync(runtime, transport=lambda _access: fake.transport())
    assert runtime.keys is not None
    ids, accesses = [], []
    async with sessions() as db:
        instance = PortainerInstance(
            name="portainer-example", url="https://portainer.example.test", version="2.45.5"
        )
        crypto.seal(runtime.keys.db_secrets, instance, "api_key", PORTAINER_KEY.encode())
        db.add(instance)
        for i in range(destinations):
            folder = tmp_path / f"destination-{i}"
            folder.mkdir()
            row = Destination(name=f"nas-{i}", kind="local", params={"path": str(folder)})
            db.add(row)
            await db.flush()
            ids.append(row.id)
            accesses.append(
                DestinationAccess(
                    kind="local",
                    params=dict(row.params),
                    root=row.root,
                    destination_id=str(row.id),
                    label=row.name,
                )
            )
        await db.commit()
        instance_id = instance.id
    provide_destinations(*accesses)
    service = PortainerBackups(runtime, restic_binary=restic_binary, limits=limits)
    runtime.portainer_backups = service
    repositories = {str(i): FakeRepository() for i in ids}
    if restic_binary is None:
        service.restic = lambda _instance, access: FakeRestic(  # type: ignore[method-assign,assignment,return-value]
            repositories[str(access.destination_id)]
        )
    await service.recover()
    return World(runtime, fake, service, instance_id, ids, accesses, repositories)
