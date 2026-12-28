"""Fixtures of the stage 9 tests: a small runtime, a node with one stack and its repository,
copies with their operations, recording alert hooks, a fake restic program and a local access
to real restic repositories. Every value is invented (node-example, example.test)."""

import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.db.models import Node, Operation, Stack
from ferryway_central.db.models_destinations import Destination, Repository
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.maintenance import restic as mr
from ferryway_central.maintenance.hooks import NoCopiesInUse, NoRounds, TargetRef
from ferryway_central.recovery.hold import SettingHold

RESTIC = os.environ.get("FERRYWAY_TEST_RESTIC")
FAKE_PROGRAM = str(Path(__file__).with_name("fake_restic_program.py"))
PASSWORD = "test-only-repository-password-0123456789"  # noqa: S105 - fake test value


def hexid(n: int, prefix: str = "") -> str:
    """A 64-character snapshot id."""
    return (prefix + f"{n:x}").rjust(64, "0")[-64:]


class RecordingAlerts:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def integrity_check_failed(
        self,
        db: AsyncSession,
        ref: TargetRef,
        *,
        reason: str,
        num_errors: int | None,
        operation_id: UUID | None,
    ) -> None:
        self.events.append(
            ("integrity_check_failed", {"target": ref.target, "reason": reason, "n": num_errors})
        )

    async def integrity_check_passed(self, db: AsyncSession, ref: TargetRef) -> None:
        self.events.append(("integrity_check_passed", {"target": ref.target}))

    async def unknown_copy(self, db: AsyncSession, ref: TargetRef, snapshot_id: str) -> None:
        self.events.append(("unknown_copy", {"target": ref.target, "snapshot": snapshot_id}))

    async def unknown_copy_closed(
        self, db: AsyncSession, repository_id: UUID, snapshot_id: str
    ) -> None:
        self.events.append(("unknown_copy_closed", {"snapshot": snapshot_id}))

    def names(self) -> list[str]:
        return [name for name, _ in self.events]


class Rounds:
    def __init__(self) -> None:
        self.running = False

    async def busy(self) -> bool:
        return self.running

    async def wait_idle(self) -> None:
        return None


class InUse:
    def __init__(self) -> None:
        self.copies: set[UUID] = set()

    async def open_copies(self, db: AsyncSession, repository_id: UUID) -> set[UUID]:
        return set(self.copies)


class FakeAccess:
    """Every repository is the fake program over one state file per repository."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def state_path(self, key: object) -> Path:
        return self.root / f"state-{key}.json"

    def state(self, key: object) -> dict[str, Any]:
        path = self.state_path(key)
        return json.loads(path.read_text()) if path.exists() else {"snapshots": []}

    def write(self, key: object, state: dict[str, Any]) -> None:
        self.state_path(key).write_text(json.dumps(state))

    def _command(self, key: object) -> mr.Command:
        path = self.state_path(key)
        if not path.exists():
            self.write(key, {"snapshots": []})
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RESTIC_PASSWORD": PASSWORD}
        return mr.Command(sys.executable, [FAKE_PROGRAM, str(path)], env, [PASSWORD])

    @asynccontextmanager
    async def repository(self, repository_id: UUID) -> AsyncIterator[mr.Command]:
        yield self._command(repository_id)

    @asynccontextmanager
    async def catalog(self, destination_id: UUID) -> AsyncIterator[mr.Command]:
        yield self._command(f"catalog-{destination_id}")

    @asynccontextmanager
    async def portainer(self, instance_id: UUID, destination_id: UUID) -> AsyncIterator[mr.Command]:
        yield self._command(f"portainer-{instance_id}-{destination_id}")


class LocalAccess:
    """Real restic on local repositories under ``root`` (``repos/<id>``, ``catalog-<id>``)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, repository_id: UUID) -> Path:
        return self.root / "repos" / str(repository_id)

    def command(self, location: Path) -> mr.Command:
        assert RESTIC is not None
        env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "RESTIC_PASSWORD": PASSWORD}  # noqa: S108
        return mr.Command(RESTIC, ["-r", str(location), "--no-cache"], env, [PASSWORD])

    @asynccontextmanager
    async def repository(self, repository_id: UUID) -> AsyncIterator[mr.Command]:
        yield self.command(self.path(repository_id))

    @asynccontextmanager
    async def catalog(self, destination_id: UUID) -> AsyncIterator[mr.Command]:
        yield self.command(self.root / f"catalog-{destination_id}")

    @asynccontextmanager
    async def portainer(self, instance_id: UUID, destination_id: UUID) -> AsyncIterator[mr.Command]:
        yield self.command(self.root / f"portainer-{instance_id}-{destination_id}")


@dataclass
class MRuntime:
    """What the maintenance code reads from the runtime."""

    session_factory: async_sessionmaker[AsyncSession]
    maintenance_access: Any = None
    maintenance_alerts: RecordingAlerts = field(default_factory=RecordingAlerts)
    rounds_gate: Any = field(default_factory=NoRounds)
    copies_in_use: Any = field(default_factory=NoCopiesInUse)
    backups: Any = None
    catalog: Any = None
    destinations: Any = None
    keys: Any = None
    maintenance: Any = None
    recovery_hold: Any = field(default_factory=SettingHold)


@dataclass
class World:
    runtime: MRuntime
    node_id: UUID
    stack_id: UUID
    destination_id: UUID
    repository_id: UUID

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self.runtime.session_factory


async def make_world(
    sessions: async_sessionmaker[AsyncSession],
    access: Any = None,
    *,
    stack_name: str = "example",
    node_name: str = "node-example",
) -> World:
    async with sessions() as db:
        node = Node(name=node_name)
        db.add(node)
        await db.flush()
        stack = Stack(node_id=node.id, key=f"compose:{stack_name}", kind="compose", name=stack_name)
        destination = Destination(
            name=f"local-{stack_name}", kind="local", params={"path": "/srv/example"}
        )
        db.add_all([stack, destination])
        await db.flush()
        repo = Repository(
            stack_id=stack.id,
            destination_id=destination.id,
            status="ready",
            restic_id="f" * 64,
            path="repos/x",
        )
        repo.path = f"repos/{repo.id}"
        db.add(repo)
        await db.commit()
        world = World(
            MRuntime(sessions, maintenance_access=access),
            node.id,
            stack.id,
            destination.id,
            repo.id,
        )
    return world


async def add_stack(world: World, name: str) -> tuple[UUID, UUID]:
    """A second stack on the same node and destination: (stack id, repository id)."""
    async with world.sessions() as db:
        stack = Stack(node_id=world.node_id, key=f"compose:{name}", kind="compose", name=name)
        db.add(stack)
        await db.flush()
        repo = Repository(
            stack_id=stack.id,
            destination_id=world.destination_id,
            status="ready",
            restic_id="e" * 64,
            path="repos/x",
        )
        repo.path = f"repos/{repo.id}"
        db.add(repo)
        await db.commit()
        return stack.id, repo.id


async def add_copy(
    world: World,
    at: datetime,
    *,
    data_id: str,
    meta_id: str | None = None,
    kind: str = "scheduled",
    complete: bool = True,
    status: str = "ok",
    pinned: bool = False,
    stack_id: UUID | None = None,
    repository_id: UUID | None = None,
    snapshot_time: datetime | None = None,
) -> tuple[UUID, UUID]:
    """A finished backup at ``at`` with its copy: (copy id, operation id)."""
    async with world.sessions() as db:
        op = Operation(
            type="backup",
            node_id=world.node_id,
            stack_id=stack_id or world.stack_id,
            status="succeeded",
            requested_by="system",
            deadline_at=at + timedelta(minutes=5),
            created_at=at - timedelta(minutes=1),
            sent_at=at - timedelta(minutes=1),
            started_at=at - timedelta(seconds=50),
            finished_at=at + timedelta(minutes=2),
            repository_id=repository_id or world.repository_id,
            copy_kind=kind,
        )
        db.add(op)
        await db.flush()
        copy = BackupCopy(
            stack_id=stack_id or world.stack_id,
            repository_id=repository_id or world.repository_id,
            operation_id=op.id,
            node_id=world.node_id,
            kind=kind,
            data_snapshot_id=data_id,
            meta_snapshot_id=meta_id,
            snapshot_time=snapshot_time or at,
            complete=complete,
            unreadable_count=0 if complete else 1,
            status=status,
            pinned=pinned,
            created_at=at + timedelta(minutes=2),
        )
        db.add(copy)
        await db.commit()
        return copy.id, op.id


def snap(
    snapshot_id: str,
    at: datetime,
    *,
    host: str,
    tags: list[str] | None = None,
    paths: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": snapshot_id,
        "time": at.isoformat(),
        "hostname": host,
        "tags": tags or [],
        "paths": paths or ["/data"],
    }


async def drain(svc: Any, lane: str | None = None) -> int:
    """Run every maintenance job that may run now, one after the other, in the caller's task
    (the lanes do the same in the background). Test helper only."""
    from ferryway_central.clock import utcnow

    ran = 0
    for name in (lane,) if lane else ("quick", "heavy"):
        while True:
            job = await svc._take(name)
            if job is None:
                break
            await svc._run(job)
            ran += 1
    if lane in (None, "heavy"):
        await svc._advance_passes(utcnow())
    return ran
