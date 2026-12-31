"""The stage 5 adapter behind the backup's storage interface
(:mod:`ferryway_central.destinations.backup_storage`), with the fake rclone and restic programs:
the stack's repository, its creation and the refusals that keep the stack untouched, free
space, restic calls with the password in the environment only."""

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from ferryway_central.backup.storage import StorageError
from ferryway_central.destinations.backup_storage import DestinationStorage
from ferryway_central.restic import ResticError
from tests.agents import add_node
from tests.destinations_fixtures import (
    Env,
    add_stack,
    central,
    create_destination,
    link_stack,
    local_form,
)
from tests.helpers import Clock, install_clock


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e


def calls(env: Env) -> list[dict[str, Any]]:
    assert env.log is not None
    return [json.loads(line) for line in env.log.read_text().splitlines()]


def storage_error(env: Env, fn: Any, *args: Any) -> StorageError:
    with pytest.raises(StorageError) as info:
        env.call(fn, *args)
    return info.value


def test_runtime_uses_the_adapter(env: Env) -> None:
    assert isinstance(env.runtime.backup_storage, DestinationStorage)


def test_repository_created_on_the_stack_destination(env: Env) -> None:
    storage: DestinationStorage = env.runtime.backup_storage
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    assert storage_error(env, storage.repository_for, stack_id).code == "no_destination"

    dest = create_destination(env, local_form(env.work / "nas"))
    link_stack(env, stack_id, dest["id"])
    ref = env.call(storage.repository_for, stack_id)
    assert str(ref.destination_id) == dest["id"]
    assert env.call(storage.repository_for, stack_id) == ref  # one repository per stack
    env.call(storage.ensure_repository, ref.id)
    repo_dir = env.work / "nas" / "ferryway" / "repos" / str(ref.id)
    assert (repo_dir / "config").is_file()
    env.call(storage.ensure_repository, ref.id)  # opens it again, no second init
    assert sum(1 for e in calls(env) if e["tool"] == "restic" and "init" in e["argv"]) == 1

    restic = storage.restic(ref.id)
    assert env.call(restic.snapshots, ["fw-kind=data"]) == []
    password = env.runtime.keys.repository_password(ref.id)
    restic_calls = [e for e in calls(env) if e["tool"] == "restic"]
    assert all("RESTIC_PASSWORD" in e["env"] for e in restic_calls)
    assert all(password not in " ".join(e["argv"]) for e in restic_calls)

    space = env.call(storage.space, ref.id)
    assert space.free_bytes is None or space.free_bytes > 0

    # A lost repository is never created again: the preparation fails, stack untouched.
    shutil.rmtree(repo_dir)
    err = storage_error(env, storage.ensure_repository, ref.id)
    assert err.code == "repository_missing"
    assert str(env.work) not in str(err)
    assert not (repo_dir / "config").exists()


def test_password_mismatch_and_locked_repository(env: Env) -> None:
    storage: DestinationStorage = env.runtime.backup_storage
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    dest = create_destination(env, local_form(env.work / "nas"))
    link_stack(env, stack_id, dest["id"])
    ref = env.call(storage.repository_for, stack_id)
    env.call(storage.ensure_repository, ref.id)
    repo_dir = env.work / "nas" / "ferryway" / "repos" / str(ref.id)

    (repo_dir / "LOCKED").touch()
    with pytest.raises(ResticError) as info:
        env.call(storage.restic(ref.id).snapshots, [])
    assert info.value.code == "locked"
    (repo_dir / "LOCKED").unlink()

    config = repo_dir / "config"
    config.write_text(json.dumps({**json.loads(config.read_text()), "pw": "0" * 64}))
    assert storage_error(env, storage.ensure_repository, ref.id).code == "repository_password"


def test_disabled_destination_refused(env: Env) -> None:
    storage: DestinationStorage = env.runtime.backup_storage
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    dest = create_destination(env, local_form(env.work / "nas"))
    link_stack(env, stack_id, dest["id"])
    ref = env.call(storage.repository_for, stack_id)

    async def disable() -> None:
        from ferryway_central.db.models_destinations import Destination

        async with env.runtime.session_factory() as db:
            row = await db.get(Destination, ref.destination_id)
            row.enabled = False
            await db.commit()

    env.call(disable)
    assert storage_error(env, storage.repository_for, stack_id).code == "destination_disabled"
    assert storage_error(env, storage.ensure_repository, ref.id).code == "destination_disabled"


def test_a_schedule_writes_to_its_own_destination(env: Env) -> None:
    """The copy goes where the schedule says; a stack that had no destination takes that one, a
    stack that had one keeps it."""
    storage: DestinationStorage = env.runtime.backup_storage
    node = add_node(env.client, env.agent, env.c, env.admin)
    own, other = add_stack(env, node.node_id, "own"), add_stack(env, node.node_id, "none")
    nas = create_destination(env, local_form(env.work / "nas"))
    usb = create_destination(env, local_form(env.work / "usb", name="usb-example"))
    link_stack(env, own, nas["id"])

    ref = env.call(storage.repository_for, own, UUID(usb["id"]))
    assert str(ref.destination_id) == usb["id"]
    env.call(storage.ensure_repository, ref.id, UUID(usb["id"]))
    assert (env.work / "usb" / "ferryway" / "repos" / str(ref.id) / "config").is_file()
    assert str(env.call(storage.repository_for, own).destination_id) == nas["id"]

    assert storage_error(env, storage.repository_for, other).code == "no_destination"
    env.call(storage.repository_for, other, UUID(usb["id"]))
    assert str(env.call(storage.repository_for, other).destination_id) == usb["id"]
