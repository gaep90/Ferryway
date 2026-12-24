"""Helpers for stage 5 tests: a running central whose rclone and restic are the fakes of
:mod:`tests.fake_tools` (or the real programs), destinations created through the API, and
real database rows for stacks, repositories and operations in progress (no test-only route:
grants come from :func:`ferryway_central.destinations.grants.create`, as the backup stage will
create them). All values are invented."""

import asyncio
import logging
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from ferryway_central.backup.service import BackupService
from ferryway_central.clock import utcnow
from ferryway_central.config import Settings
from ferryway_central.db.models import Operation, OperationStatus, Stack
from ferryway_central.db.models_destinations import (
    GrantMode,
    Repository,
    RepositoryStatus,
    StackDestination,
)
from ferryway_central.destinations import grants
from ferryway_central.security import pki
from tests import fake_tools
from tests.agents import agent_client
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    Admin,
    Clock,
    complete_setup,
    login,
    running,
    step_up,
)


def ca_pem() -> str:
    return pki.create_ca().cert_pem


@contextmanager
def short_dir(prefix: str = "wa5-") -> Iterator[Path]:
    """A directory with a short path (a unix socket path is limited to 107 bytes)."""
    path = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@dataclass
class Env:
    client: TestClient
    agent: TestClient
    admin: Admin
    c: Clock
    settings: Settings
    log: Path | None
    work: Path

    @property
    def runtime(self) -> Any:
        return self.client.app.state.runtime  # type: ignore[attr-defined]

    def call(self, fn: Any, *args: Any) -> Any:
        portal = self.client.portal
        assert portal is not None
        return portal.call(fn, *args)


@contextmanager
def central(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
    *,
    rclone: Path | None = None,
    restic: Path | None = None,
) -> Iterator[Env]:
    """A set-up central with a logged-in admin. Without programs given, the fakes."""
    caplog.set_level(logging.INFO)
    with short_dir() as sock:
        log = None
        if rclone is None or restic is None:
            rclone, restic, log = fake_tools.install(tmp_path / "fake")
        settings = Settings(
            data_dir=tmp_path / "data",
            database_url=database_url,
            rclone_program=rclone,
            restic_program=restic,
            rclone_socket_dir=sock,
            restic_cache_dir=tmp_path / "cache",
        )
        with running(settings, caplog) as (client, code):
            admin = complete_setup(client, code, c)
            login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
            with agent_client(client) as agent:
                yield Env(client, agent, admin, c, settings, log, tmp_path)


def local_form(path: Path, name: str = "nas-example", root: str = "ferryway") -> dict[str, Any]:
    return {"name": name, "kind": "local", "root": root, "params": {"path": str(path)}}


def create_destination(env: Env, body: dict[str, Any]) -> dict[str, Any]:
    r = env.client.post("/api/v1/destinations", json=body, headers=step_up(env.c, env.admin.secret))
    assert r.status_code == 201, r.text
    out: dict[str, Any] = r.json()
    return out


async def _add(runtime: Any, *rows: Any) -> None:
    async with runtime.session_factory() as db:
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()


def add_stack(env: Env, node_id: str | UUID, name: str = "example") -> UUID:
    stack = Stack(node_id=UUID(str(node_id)), key=f"compose:{name}", kind="compose", name=name)
    env.call(_add, env.runtime, stack)
    return stack.id


def link_stack(env: Env, stack_id: UUID, destination_id: str | UUID) -> None:
    r = env.client.put(
        f"/api/v1/stacks/{stack_id}/destination", json={"destination_id": str(destination_id)}
    )
    assert r.status_code == 200, r.text


def ready_repository(env: Env, stack_id: UUID, destination_id: str | UUID) -> UUID:
    """A repository row marked ready (for permission tests that need no restic)."""
    repo = Repository(
        stack_id=stack_id,
        destination_id=UUID(str(destination_id)),
        status=RepositoryStatus.READY.value,
    )
    repo.path = f"repos/{repo.id}"
    env.call(
        _add,
        env.runtime,
        StackDestination(stack_id=stack_id, destination_id=repo.destination_id),
        repo,
    )
    return repo.id


def without_backup_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """For operations written straight to the database (:func:`start_operation`): their node is
    not connected, so the central's sweep, every 5 seconds, would make them "outcome unknown"
    in the middle of a test."""

    async def run(_self: BackupService) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(BackupService, "run", run)


def start_operation(
    env: Env,
    node_id: str | UUID,
    stack_id: UUID,
    repository_id: UUID,
    mode: GrantMode = GrantMode.WRITE,
    *,
    status: OperationStatus = OperationStatus.SENT,
    deadline: timedelta = timedelta(hours=1),
) -> tuple[UUID, UUID]:
    """A real operation row in progress for the node, and its grant (as the sending stage
    would create them, in one transaction). Returns (operation id, grant id)."""

    async def _go() -> tuple[UUID, UUID]:
        now = utcnow()
        async with env.runtime.session_factory() as db:
            op = Operation(
                type="backup" if mode == GrantMode.WRITE else "restore.data",
                node_id=UUID(str(node_id)),
                stack_id=stack_id,
                status=status.value,
                requested_by="system",
                params={},
                deadline_at=now + deadline,
                created_at=now,
            )
            db.add(op)
            await db.flush()
            repo = await db.get(Repository, repository_id)
            assert repo is not None
            async with grants.granting(repository_id):
                grant = await grants.create(db, operation=op, repository=repo, mode=mode, now=now)
                await db.commit()
            return op.id, grant.id

    result: tuple[UUID, UUID] = env.call(_go)
    return result
