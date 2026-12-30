"""Stage 5 destinations behind the catalog copy and the recovery (stage 11), with the fake
rclone and restic programs: the registered kinds, the catalog targets of a running central,
locations reached through rclone (credentials only in the environment), folder listing and the
expected repositories of the comparison."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from ferryway_central.db.models_destinations import Destination, Repository
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.destinations import recovery_link
from ferryway_central.recovery import compare, locations
from ferryway_central.recovery.restic import Restic, ResticError
from tests import fake_tools
from tests.agents import add_node
from tests.destinations_fixtures import (
    Env,
    add_stack,
    central,
    create_destination,
    local_form,
    ready_repository,
)
from tests.helpers import Clock, install_clock

PASSWORD = "test-only-smb-pass-2"  # noqa: S105 - fake test value
SNAP = "3" * 64
META = "4" * 64


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[Env]:
    with central(tmp_path, database_url, caplog, c) as e:
        yield e
    locations.set_destinations_provider(None)
    compare.unregister_expected_provider(recovery_link.expected_repositories)


def smb_form() -> dict[str, Any]:
    return {
        "name": "smb-example",
        "kind": "smb",
        "params": {"host": "nas.example.test", "user": "backup", "share": "backup"},
        "secrets": {"password": PASSWORD},
    }


def test_kinds_and_catalog_targets(env: Env) -> None:
    assert set(locations.kinds()) >= {"local", "nfs", "smb", "sftp", "ftp", "s3"}
    local = create_destination(env, local_form(env.work / "nas"))
    smb = create_destination(env, smb_form())

    async def targets() -> list[locations.CatalogTarget]:
        async with env.runtime.session_factory() as db:
            return await locations.catalog_targets(db, env.runtime.keys)

    found = {t.key: t for t in env.call(targets)}
    assert set(found) == {local["id"], smb["id"]}
    assert found[local["id"]].location is not None
    assert found[local["id"]].location.repository == str(env.work / "nas" / "ferryway" / "catalog")
    loc = found[smb["id"]].location
    assert loc is not None and loc.repository == "rclone:DEST:backup/ferryway/catalog"
    assert loc.options[0] == "-o" and loc.options[1].startswith("rclone.program=")
    assert loc.env["RCLONE_CONFIG"] == "notfound" and loc.env["RCLONE_CONFIG_DEST_TYPE"] == "smb"
    # The password travels obscured in the environment only, never in the label or repr.
    assert PASSWORD not in loc.env.values() and loc.env["RCLONE_CONFIG_DEST_PASS"]
    assert PASSWORD not in loc.label and PASSWORD not in repr(loc) and PASSWORD not in repr(found)

    # A disabled destination is not a catalog target.
    async def disable() -> None:
        async with env.runtime.session_factory() as db:
            row = await db.get(Destination, UUID(smb["id"]))
            assert row is not None
            row.enabled = False
            await db.commit()

    env.call(disable)
    assert {t.key for t in env.call(targets)} == {local["id"]}


def test_rclone_folders(env: Env) -> None:
    create_destination(env, smb_form())

    async def accesses() -> list[locations.DestinationAccess]:
        async with env.runtime.session_factory() as db:
            return await locations.destinations(db, env.runtime.keys)

    (access,) = env.call(accesses)
    assert access.label == "smb-example" and dict(access.secrets) == {"password": PASSWORD}
    assert env.call(locations.repository_folders, access) is None  # no repos/ folder yet
    remote = env.work / "fake" / "remotes" / "smb" / "nas.example.test" / "backup" / "ferryway"
    repo_id = "01930000-0000-7000-8000-0000000000a1"
    (remote / "repos" / repo_id).mkdir(parents=True)
    (remote / "repos" / "not-a-uuid").mkdir()
    (remote / "repos" / "file.txt").write_text("x")
    assert env.call(locations.repository_folders, access) == [repo_id]


def test_expected_repositories(env: Env) -> None:
    node = add_node(env.client, env.agent, env.c, env.admin)
    stack_id = add_stack(env, node.node_id)
    dest = create_destination(env, local_form(env.work / "nas"))
    repo_id = ready_repository(env, stack_id, dest["id"])

    async def seed() -> None:
        async with env.runtime.session_factory() as db:
            repo = await db.get(Repository, repo_id)
            assert repo is not None
            repo.restic_id = "ab" * 32
            db.add(
                BackupCopy(
                    stack_id=stack_id,
                    repository_id=repo_id,
                    kind="manual",
                    data_snapshot_id=SNAP,
                    meta_snapshot_id=META,
                    complete=True,
                    unreadable_count=0,
                    status="ok",
                    meta_attempts=1,
                    pinned=False,
                )
            )
            await db.commit()

    env.call(seed)

    async def expected() -> list[compare.ExpectedRepository] | None:
        async with env.runtime.session_factory() as db:
            return await compare.expected_repositories(db)

    found = env.call(expected)
    assert found == [compare.ExpectedRepository(str(repo_id), dest["id"], frozenset({SNAP, META}))]
    assert UUID(found[0].id) == repo_id


def test_clear_password_never_in_a_restic_error(env: Env) -> None:
    """rclone may print the clear password of a refused login; the catalog's restic error
    (shown to admins, logged) never carries it."""
    access = locations.DestinationAccess(
        kind="smb",
        params={"host": "nas.example.test", "user": "backup", "share": "backup"},
        secrets={"password": fake_tools.WRONG_PASSWORD},
    )
    location = locations.catalog_location(access)
    restic = Restic(location, "test-only-catalog-pw", binary=str(env.settings.restic_program))
    with pytest.raises(ResticError) as err:
        env.call(restic.snapshots)
    assert "login refused" in str(err.value)
    assert fake_tools.WRONG_PASSWORD not in str(err.value)


def test_sftp_without_a_pinned_key_is_refused(env: Env) -> None:
    # The restore wizard reaches the same kinds: rclone without HOST_KEYS would accept any
    # server and send it the password (MITM).
    access = locations.DestinationAccess(
        kind="sftp",
        params={"host": "192.0.2.50", "user": "backup"},
        secrets={"password": PASSWORD},
    )
    with pytest.raises(locations.LocationError) as err:
        env.call(locations.repository_folders, access)
    assert err.value.code == "host_key_required"
    assert PASSWORD not in str(err.value)
