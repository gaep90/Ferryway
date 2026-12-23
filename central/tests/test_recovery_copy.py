"""Catalog copies with real restic (local repository): write, retention by explicit ids,
identical copies skipped, triggers, comparison probe. Pure parts run without restic."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central import audit, settings_store
from ferryway_central.db.models import AuditEntry, Outcome
from ferryway_central.recovery import catalog_format, compare, copier, hold, locations, restic
from ferryway_central.recovery.compare import (
    DestinationProbe,
    ExpectedRepository,
    FoundRepository,
)
from ferryway_central.recovery.hold import SettingHold
from ferryway_central.recovery.restic import (
    RepositoryLocation,
    RepositoryNotFoundError,
    Restic,
    Snapshot,
    WrongPasswordError,
)
from ferryway_central.security import keys
from tests.conftest import REPO_ROOT
from tests.recovery_fixtures import (
    RESTIC,
    keyset,
    local_access,
    needs_restic,
    populate,
    provide_destinations,
    registry_reset,  # noqa: F401 - fixture
)


class FakeRuntime:
    def __init__(self, engine: AsyncEngine, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.engine = engine
        self.session_factory = sessions
        self.keys: keys.KeySet | None = keyset()
        self.setup_completed = True
        self.recovery_hold = SettingHold()


def snap(i: int) -> Snapshot:
    at = datetime(2026, 12, 10, 10, 0, tzinfo=UTC) + timedelta(minutes=i)
    return Snapshot(id=f"{i:064x}", time=at, hostname="ferryway-central", tags=(), paths=())


# --- pure ----------------------------------------------------------------------------------


def test_catalog_password_matches_the_shared_vectors() -> None:
    data = json.loads((REPO_ROOT / "testdata" / "key-derivation-vectors.json").read_text())
    vectors = [v for v in data["vectors"] if v["label"] == keys.LABEL_CATALOG]
    assert len(vectors) >= 3
    for v in vectors:
        master = keys.parse_master_key(v["master_key"])
        assert keys.catalog_password(master) == v["expected_password"]
        assert keys.KeySet(master).catalog_password() == v["expected_password"]


def test_retention_keeps_the_30_newest() -> None:
    snaps = [snap(i) for i in range(32)]
    forget = copier.to_forget(list(reversed(snaps)))
    assert copier.KEEP == 30
    assert forget == [snaps[1].id, snaps[0].id]
    assert copier.to_forget(snaps[:30]) == []


def test_config_change_filter() -> None:
    assert copier.is_config_change("node.revoke", "success")
    assert copier.is_config_change("destination.create", "success")
    assert not copier.is_config_change("node.revoke", "failure")
    ignored = ("auth.login", "setup.finish", "catalog.copy", "definition.reveal", "portainer.test")
    for action in ignored:
        assert not copier.is_config_change(action, "success")


def test_safe_message_masks_and_shortens() -> None:
    stderr = (
        b"some progress\n"
        b'{"message_type":"exit_error","code":12,"message":"Fatal: wrong password pw-test-only"}\n'
    )
    assert restic.safe_message(stderr, ["pw-test-only"]) == "Fatal: wrong password ***"
    assert len(restic.safe_message(b"x" * 5000)) == 300
    assert restic.safe_message(b"plain last line\n\n") == "plain last line"


def test_safe_message_masks_the_longest_secret_first() -> None:
    # A short value found inside a longer secret must not leave the secret's other part.
    key = "invented-key-22-material"
    stderr = f"Fatal: rclone said {key}".encode()
    out = restic.safe_message(stderr, ["22", key])
    assert out == "Fatal: rclone said ***" and "material" not in out


def test_location_repr_hides_the_environment() -> None:
    loc = RepositoryLocation("rclone:DEST:root/catalog", "dest", env={"X": "test-only-cred"})
    assert "test-only-cred" not in repr(loc)
    assert "test-only-cred" not in repr(Restic(loc, "test-only-password"))


def test_local_kind_checks_paths(tmp_path: Path) -> None:
    access = local_access(tmp_path)
    assert locations.catalog_location(access).repository == str(tmp_path / "ferryway" / "catalog")
    assert locations.check_root("/abs/") == "abs"
    for bad_root in ("../x", "a/../b", "", "/", "a\\b"):
        with pytest.raises(locations.LocationError):
            locations.catalog_location(
                locations.DestinationAccess(
                    kind="local", params={"path": str(tmp_path)}, root=bad_root
                )
            )
    with pytest.raises(locations.LocationError):
        locations.catalog_location(
            locations.DestinationAccess(kind="local", params={"path": "relative/dir"})
        )
    with pytest.raises(locations.LocationError) as err:
        locations.catalog_location(locations.DestinationAccess(kind="webdav"))
    assert err.value.code == "kind_unsupported"


async def test_probe_leaves_out_the_first_pass_of_a_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup reads the data once with the stack running (``fw-kind=hot``): no catalog lists
    that snapshot, so the comparison never calls it unknown. The hot copy of a migration
    (``fw-copy=precopy``) is in the catalog: without it here it would look lost."""

    async def snapshots(self: Any, *tags: str) -> list[Any]:
        at = {"time": "2026-12-23T10:00:00Z"}
        return [
            Snapshot.from_json({**at, "id": "a" * 64, "tags": ["fw-op=x", "fw-kind=data"]}),
            Snapshot.from_json({**at, "id": "b" * 64, "tags": ["fw-op=x", "fw-kind=hot"]}),
            Snapshot.from_json({**at, "id": "c" * 64}),
            Snapshot.from_json(
                {**at, "id": "d" * 64, "tags": ["fw-op=y", "fw-kind=data", "fw-copy=precopy"]}
            ),
        ]

    monkeypatch.setattr(compare.Restic, "snapshots", snapshots)
    monkeypatch.setattr(compare.locations, "repository_location", lambda *_: object())
    found = await compare._probe_repository(None, REPO_FOR_PROBE, _AnyKeys(), None)  # type: ignore[arg-type]
    assert found.status == "ok" and found.snapshot_ids == {"a" * 64, "c" * 64, "d" * 64}


REPO_FOR_PROBE = "0190aaaa-0000-7000-8000-0000000000e1"


class _AnyKeys:
    def repository_password(self, _repository_id: Any) -> str:
        return "test-only"


def test_compare_reports_each_kind_of_difference() -> None:
    a, b, c, d = (str(UUID(int=i)) for i in (1, 2, 3, 4))
    expected = [
        ExpectedRepository(a, "dest-1", frozenset({"s1", "s2"})),
        ExpectedRepository(b, "dest-1", None),
        ExpectedRepository(c, "dest-2", None),
    ]
    probes = [
        DestinationProbe(
            "dest-1",
            "first",
            checked=True,
            repositories=[
                FoundRepository(a, "ok", frozenset({"s2", "s3"})),
                FoundRepository(d, "wrong_password"),
            ],
        ),
        DestinationProbe("dest-2", "second", checked=False, message="cannot be reached"),
    ]
    kinds = sorted((x.kind, x.repository_id or "") for x in compare.compare(expected, probes))
    assert kinds == sorted(
        [
            ("destination_not_checked", ""),
            ("repository_unreadable", d),
            ("snapshot_missing", a),
            ("snapshot_unknown", a),
            ("repository_missing", b),
            ("destination_not_checked", c),
            ("repository_unknown", d),
        ]
    )


def test_compare_without_catalog_side_never_reports_missing() -> None:
    probes = [DestinationProbe(None, "wizard", checked=True, repositories=[])]
    assert compare.compare(None, probes) == []
    # A probe without a catalog id cannot prove a repository missing.
    expected = [ExpectedRepository(str(UUID(int=1)), "dest-9", None)]
    kinds = [x.kind for x in compare.compare(expected, probes)]
    assert kinds == ["destination_not_checked"]


# --- restic ------------------------------------------------------------------------------


@needs_restic
async def test_restic_exit_codes(tmp_path: Path) -> None:
    loc = RepositoryLocation(str(tmp_path / "repo"), "test")
    with pytest.raises(RepositoryNotFoundError):
        await Restic(loc, "test-only-pw-1", binary=RESTIC).snapshots()
    await Restic(loc, "test-only-pw-1", binary=RESTIC).init()
    with pytest.raises(WrongPasswordError) as err:
        await Restic(loc, "test-only-pw-2", binary=RESTIC).snapshots()
    assert "test-only-pw" not in str(err.value)


@needs_restic
async def test_write_keeps_the_newest_and_reads_other_hosts(tmp_path: Path) -> None:
    r = Restic(RepositoryLocation(str(tmp_path / "catalog"), "test"), "test-only-pw", binary=RESTIC)
    ids = [await copier.write_catalog(r, f'{{"n":{i}}}'.encode(), "0003", keep=3) for i in range(5)]
    snaps = copier.newest_first(await r.snapshots(copier.TAG))
    assert [s.id for s in snaps] == list(reversed(ids[-3:]))
    assert snaps[0].hostname == copier.HOST
    assert set(snaps[0].tags) == {"ferryway-catalog", "fw-format=1", "fw-schema=0003"}
    assert await r.dump(snaps[0].id, "/" + catalog_format.FILENAME) == b'{"n":4}'
    # A catalog written by a central with another host name is found too.
    other = await r.backup_stdin(
        b'{"n":9}', filename=catalog_format.FILENAME, host="other-host", tags=[copier.TAG]
    )
    assert copier.newest_first(await r.snapshots(copier.TAG))[0].id == other


@needs_restic
async def test_copier_writes_every_target_and_skips_identical_catalogs(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    tmp_path: Path,
    registry_reset: None,  # noqa: F811
) -> None:
    await populate(session_factory, keyset())
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    provide_destinations(
        local_access(first, destination_id="dest-1"), local_access(second, destination_id="dest-2")
    )
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory), restic_binary=RESTIC)  # type: ignore[arg-type]
    try:
        results = await cp.copy_now("test")
        assert [(r.key, r.ok, r.skipped) for r in results] == [
            ("dest-1", True, False),
            ("dest-2", True, False),
        ]
        again = await cp.copy_now("test")
        assert all(r.ok and r.skipped for r in again)
        async with session_factory() as s:
            state = await settings_store.get(s, copier.CATALOG_STATE)
            # A configuration change: the next copy is written.
            await audit.record(s, action="node.revoke", actor="system")
            await s.commit()
        assert set(state["targets"]) == {"dest-1", "dest-2"}
        assert state["last_success_at"]
        assert cp.pending  # the audit entry scheduled a copy
        third = await cp.copy_now("test")
        assert all(r.ok and not r.skipped for r in third)
        ks = keyset()
        r = Restic(
            locations.catalog_location(local_access(first)), ks.catalog_password(), binary=RESTIC
        )
        assert len(await r.snapshots(copier.TAG)) == 2
    finally:
        await cp.close()


@needs_restic
async def test_failed_copy_is_audited_without_secrets(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    tmp_path: Path,
    registry_reset: None,  # noqa: F811
) -> None:
    # A catalog repository made with another password: the copy fails with exit 12.
    access = local_access(tmp_path)
    await Restic(locations.catalog_location(access), "test-only-other", binary=RESTIC).init()
    provide_destinations(access)
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory), restic_binary=RESTIC)  # type: ignore[arg-type]
    try:
        results = await cp.copy_now("test")
        assert [(r.ok, r.code) for r in results] == [(False, "master_key_wrong")]
        async with session_factory() as s:
            entries, _ = await audit.query(s, audit.AuditFilter(action="catalog.copy"), limit=5)
        assert [e.outcome for e in entries] == [Outcome.FAILURE.value]
        assert entries[0].detail == {"reason": "master_key_wrong"}
        assert keyset().catalog_password() not in str(entries[0].detail)
    finally:
        await cp.close()


async def test_copier_without_destination_does_nothing(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    try:
        assert await cp.copy_now("test") == []
    finally:
        await cp.close()


async def test_triggers_debounce_and_run(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    cp = copier.CatalogCopier(
        FakeRuntime(migrated, session_factory),  # type: ignore[arg-type]
        change_delay=timedelta(milliseconds=300),
        change_max_delay=timedelta(seconds=5),
    )
    calls: list[str] = []

    async def fake_copy(reason: str = "manual") -> list[Any]:
        calls.append(reason)
        return []

    cp.copy_now = fake_copy  # type: ignore[method-assign]
    task = asyncio.create_task(cp.run())

    async def until(condition: Any, timeout: float = 5.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            assert asyncio.get_running_loop().time() < deadline, "timed out"
            await asyncio.sleep(0.02)

    try:
        cp.notify_config_change()
        first_due = cp._due
        cp.notify_config_change()  # a later change moves the copy
        assert cp._due is not None and first_due is not None and cp._due >= first_due
        assert calls == []
        await until(lambda: calls == ["config_change"])
        cp.notify_round_finished()
        await until(lambda: calls == ["config_change", "round"])
        assert not cp.pending
    finally:
        await cp.close()
        await asyncio.wait_for(task, 2)


async def test_no_copy_while_the_recovery_hold_lasts(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    """Owner decision of 11 Dec (stage 11, Resolved 22): a central rebuilt from the catalog
    writes (and prunes) no catalog copy until an administrator confirms that the old central
    is off; due copies are dropped, the confirmation asks for one."""
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    calls: list[str] = []

    async def fake_copy(reason: str = "manual") -> list[Any]:
        calls.append(reason)
        return []

    cp.copy_now = fake_copy  # type: ignore[method-assign]
    checked: list[bool] = []
    real_held = cp.held

    async def held() -> bool:
        checked.append(await real_held())
        return checked[-1]

    cp.held = held  # type: ignore[method-assign]
    async with session_factory() as db:
        value = hold.initial_value(snapshot_id="ab" * 32, catalog_created_at=datetime.now(UTC))
        await settings_store.set_value(db, hold.HOLD, value)
        await db.commit()
    task = asyncio.create_task(cp.run())
    try:
        cp.notify_round_finished()
        for _ in range(100):
            if checked:
                break
            await asyncio.sleep(0.02)
        assert checked == [True] and not cp.pending and calls == []
        async with session_factory() as db:
            assert await hold.release(db) is not None
            await db.commit()
        cp.notify_round_finished()
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.02)
        assert calls == ["round"] and checked == [True, False]
    finally:
        await cp.close()
        await asyncio.wait_for(task, 2)


async def test_change_delay_is_capped() -> None:
    cp = copier.CatalogCopier(
        FakeRuntime(None, None),  # type: ignore[arg-type]
        change_delay=timedelta(seconds=10),
        change_max_delay=timedelta(seconds=1),
    )
    try:
        cp.notify_config_change()
        assert cp._due is not None and cp._first_change is not None
        assert cp._due - cp._first_change <= 1.0
    finally:
        await cp.close()


async def test_audit_listener_is_removed_on_close(
    session_factory: async_sessionmaker[AsyncSession], migrated: AsyncEngine
) -> None:
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    await cp.close()
    async with session_factory() as s:
        s.add(AuditEntry(actor="system", action="node.revoke", outcome="success"))
        await s.commit()
    assert not cp.pending


@needs_restic
async def test_probe_lists_repositories_and_their_snapshots(
    tmp_path: Path,
    session_factory: async_sessionmaker[AsyncSession],
    registry_reset: None,  # noqa: F811
) -> None:
    ks = keyset()
    access = local_access(tmp_path)
    good, bad = UUID(int=11), UUID(int=12)
    good_loc = locations.repository_location(access, str(good))
    r = Restic(good_loc, ks.repository_password(good), binary=RESTIC)
    await r.init()
    sid = await r.backup_stdin(b"data", filename="x", host="node", tags=[])
    bad_loc = locations.repository_location(access, str(bad))
    other = Restic(bad_loc, "test-only-other", binary=RESTIC)
    await other.init()
    (tmp_path / "ferryway" / "repos" / "not-a-uuid").mkdir()
    probe = await compare.probe_destination(access, ks, binary=RESTIC)
    assert probe.checked
    found = {f.id: f for f in probe.repositories}
    assert set(found) == {str(good), str(bad)}
    assert found[str(good)].status == "ok" and found[str(good)].snapshot_ids == {sid}
    assert found[str(bad)].status == "wrong_password"

    async def provider(_s: AsyncSession) -> list[ExpectedRepository]:
        return [ExpectedRepository(str(good), "dest-1", frozenset({sid}))]

    compare.register_expected_provider(provider)
    async with session_factory() as s:
        report = await compare.run_comparison(s, ks, [access], binary=RESTIC)
        await s.commit()
        stored = await settings_store.get(s, compare.REPORT)
    assert stored == report
    kinds = sorted(d["kind"] for d in report["differences"])
    assert kinds == ["repository_unknown", "repository_unreadable"]
    assert report["catalog_checked"] is True
    assert report["destinations"] == [
        {"label": "local test destination", "checked": True, "repositories": 2, "readable": 1}
    ]


async def test_probe_of_an_empty_destination(tmp_path: Path) -> None:
    probe = await compare.probe_destination(local_access(tmp_path), keyset())
    assert probe.checked and probe.repositories == []


async def test_export_failure_is_recorded(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    tmp_path: Path,
    registry_reset: None,  # noqa: F811
) -> None:
    """A table without a model (a module not imported after a merge) is reported, not hidden."""
    async with migrated.begin() as conn:
        await conn.execute(text("CREATE TABLE stray_table (id INTEGER PRIMARY KEY)"))
    provide_destinations(local_access(tmp_path))
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    try:
        results = await cp.copy_now("test")
        assert [(r.ok, r.code) for r in results] == [(False, "catalog_unknown_table")]
        async with session_factory() as s:
            state = await settings_store.get(s, copier.CATALOG_STATE)
            entries, _ = await audit.query(s, audit.AuditFilter(action="catalog.copy"), limit=5)
        assert state["targets"]["dest-1"]["ok"] is False
        assert entries[0].detail == {"reason": "catalog_unknown_table"}
    finally:
        await cp.close()


# --- failures (review fixes) ----------------------------------------------------------------


async def _audit_failures(sessions: async_sessionmaker[AsyncSession]) -> list[AuditEntry]:
    async with sessions() as s:
        entries, _ = await audit.query(s, audit.AuditFilter(action="catalog.copy"), limit=50)
    return list(entries)


async def test_invalid_destination_is_a_failed_target_and_audited_once(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    registry_reset: None,  # noqa: F811
) -> None:
    bad = locations.DestinationAccess(
        kind="local", params={"path": "relative/path"}, destination_id="dest-bad", label="bad"
    )
    provide_destinations(bad)
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    try:
        results = await cp.copy_now("test")
        assert [(r.key, r.ok, r.code) for r in results] == [
            ("dest-bad", False, "destination_invalid")
        ]
        again = await cp.copy_now("test")  # the same lasting failure
        assert [(r.ok, r.code) for r in again] == [(False, "destination_invalid")]
        async with session_factory() as s:
            state = await settings_store.get(s, copier.CATALOG_STATE)
        assert state["targets"]["dest-bad"]["code"] == "destination_invalid"
        assert state["targets"]["dest-bad"]["last_success_at"] is None
        entries = await _audit_failures(session_factory)
        assert [e.detail for e in entries] == [{"reason": "destination_invalid"}]
    finally:
        await cp.close()


async def test_unexpected_export_error_is_recorded_without_sql(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry_reset: None,  # noqa: F811
) -> None:
    from sqlalchemy.exc import OperationalError

    async def broken(_engine: AsyncEngine) -> None:
        raise OperationalError("SELECT secret_column FROM t", {}, Exception("disk I/O error"))

    monkeypatch.setattr(catalog_format, "read_catalog", broken)
    provide_destinations(local_access(tmp_path))
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    try:
        results = await cp.copy_now("test")
        assert [(r.ok, r.code) for r in results] == [(False, "catalog_export_failed")]
        assert "SELECT" not in (results[0].error or "")
        entries = await _audit_failures(session_factory)
        assert [e.detail for e in entries] == [{"reason": "catalog_export_failed"}]
    finally:
        await cp.close()


async def test_a_broken_destinations_provider_does_not_raise(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    registry_reset: None,  # noqa: F811
) -> None:
    async def provider(_s: AsyncSession, _k: keys.KeySet) -> list[locations.DestinationAccess]:
        raise RuntimeError("cannot decrypt")

    locations.set_destinations_provider(provider)
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    try:
        results = await cp.copy_now("test")
        assert [(r.key, r.ok, r.code) for r in results] == [("", False, "catalog_copy_failed")]
        await cp.copy_now("test")
        entries = await _audit_failures(session_factory)
        assert [(e.target, e.detail) for e in entries] == [
            ("catalog", {"reason": "catalog_copy_failed"})
        ]
        async with session_factory() as s:
            state = await settings_store.get(s, copier.CATALOG_STATE)
        assert state["last_error"] == {"ok": False, "code": "catalog_copy_failed"}
        assert state["targets"] == {}
    finally:
        await cp.close()


async def test_a_config_change_does_not_delay_a_round() -> None:
    cp = copier.CatalogCopier(
        FakeRuntime(None, None),  # type: ignore[arg-type]
        change_delay=timedelta(minutes=5),
    )
    try:
        cp.notify_round_finished()
        round_due = cp._due
        cp.notify_config_change()
        assert cp._due == round_due
        cp.notify_config_change()
        assert cp._due == round_due
    finally:
        await cp.close()


@needs_restic
async def test_a_vanished_catalog_repository_is_not_recreated(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    tmp_path: Path,
    registry_reset: None,  # noqa: F811
) -> None:
    """An unmounted destination folder must not get a new, empty catalog repository; the admin
    can start one again on one destination only."""
    import shutil

    await populate(session_factory, keyset())
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    provide_destinations(
        local_access(one, destination_id="dest-1"),
        local_access(two, destination_id="dest-2"),
        locations.DestinationAccess(
            kind="local", params={"path": "not-absolute"}, destination_id="dest-3", label="bad"
        ),
    )
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory), restic_binary=RESTIC)  # type: ignore[arg-type]
    try:
        first = await cp.copy_now("test")
        assert [(r.key, r.ok) for r in first] == [
            ("dest-1", True),
            ("dest-2", True),
            ("dest-3", False),
        ]
        shutil.rmtree(one / "ferryway")
        shutil.rmtree(two / "ferryway")
        async with session_factory() as s:
            await audit.record(s, action="node.revoke", actor="system")
            await s.commit()
        second = await cp.copy_now("test")
        assert [(r.ok, r.code) for r in second] == [
            (False, "catalog_not_found"),
            (False, "catalog_not_found"),
            (False, "destination_invalid"),
        ]
        assert not (one / "ferryway").exists() and not (two / "ferryway").exists()
        async with session_factory() as s:
            state = await settings_store.get(s, copier.CATALOG_STATE)
        target = state["targets"]["dest-1"]
        assert target["ok"] is False and target["last_success_at"]
        assert target["snapshot_id"] == first[0].snapshot_id
        third = await cp.copy_now("manual", recreate="dest-1")
        assert [(r.key, r.ok, r.code) for r in third[:2]] == [
            ("dest-1", True, None),
            ("dest-2", False, "catalog_not_found"),
        ]
        assert (one / "ferryway" / "catalog").is_dir()
        assert not (two / "ferryway").exists()
    finally:
        await cp.close()


async def test_a_failed_copy_keeps_the_location_of_the_last_success(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    tmp_path: Path,
    registry_reset: None,  # noqa: F811
) -> None:
    """A destination moved to a new place whose first write fails: the state still names the
    old place, so the next attempt may create the repository at the new one."""
    old_label = "local:/mnt/old-example/ferryway/catalog"
    async with session_factory() as s:
        await settings_store.set_value(
            s,
            copier.CATALOG_STATE,
            {
                "targets": {
                    "dest-1": {
                        "label": "local test destination",
                        "location": old_label,
                        "ok": True,
                        "at": "2026-12-10T08:00:00+00:00",
                        "last_success_at": "2026-12-10T08:00:00+00:00",
                        "snapshot_id": "a" * 64,
                        "digest": "0" * 64,
                        "error": None,
                        "code": None,
                    }
                }
            },
        )
        await s.commit()
    provide_destinations(local_access(tmp_path))
    cp = copier.CatalogCopier(
        FakeRuntime(migrated, session_factory),  # type: ignore[arg-type]
        restic_binary=str(tmp_path / "no-restic-here"),
    )
    try:
        results = await cp.copy_now("test")
        assert [r.ok for r in results] == [False]
        async with session_factory() as s:
            state = await settings_store.get(s, copier.CATALOG_STATE)
        target = state["targets"]["dest-1"]
        assert target["location"] == old_label
        assert target["snapshot_id"] == "a" * 64
    finally:
        await cp.close()


async def test_catalog_copy_failure_raises_one_alert_and_a_success_closes_it(
    session_factory: async_sessionmaker[AsyncSession],
    migrated: AsyncEngine,
    registry_reset: None,  # noqa: F811
) -> None:
    from sqlalchemy import select

    from ferryway_central.db.models_alerts import Alert

    bad = locations.DestinationAccess(
        kind="local", params={"path": "relative/path"}, destination_id="dest-bad", label="bad"
    )
    provide_destinations(bad)
    cp = copier.CatalogCopier(FakeRuntime(migrated, session_factory))  # type: ignore[arg-type]
    try:
        await cp.copy_now("test")
        await cp.copy_now("test")  # the same lasting failure: counted, no second alert
        async with session_factory() as s:
            rows = list(await s.scalars(select(Alert)))
        assert [(a.event, a.key, a.status, a.occurrences) for a in rows] == [
            ("catalog_copy_failed", "catalog:dest-bad", "open", 2)
        ]
        assert rows[0].severity == "high"
        assert rows[0].params == {"destination": "bad", "reason": "destination_invalid"}

        # The next written copy to that destination resolves it; a round that reached its
        # targets also resolves a general failure.
        async with session_factory.begin() as s:
            await copier.CatalogCopier._alerts(
                s, [copier.TargetResult("", "", ok=False, code="catalog_export_failed")]
            )
        async with session_factory.begin() as s:
            await copier.CatalogCopier._alerts(
                s, [copier.TargetResult("dest-bad", "bad", ok=True, snapshot_id="a" * 64)]
            )
        async with session_factory() as s:
            states = {a.key: a.status for a in await s.scalars(select(Alert))}
        assert states == {"catalog:dest-bad": "closed", "catalog": "closed"}

        # A destination that fails, then is removed: the next round that lists its targets
        # closes its alert as "no longer monitored" (it is never tried again).
        await cp.copy_now("test")
        provide_destinations()
        await cp.copy_now("test")  # no destination left at all
        async with session_factory() as s:
            last = await s.scalar(select(Alert).order_by(Alert.created_at.desc(), Alert.id.desc()))
        assert last is not None
        assert (last.key, last.status, last.closed_by) == ("catalog:dest-bad", "closed", "gone")
        other = locations.DestinationAccess(
            kind="local", params={"path": "relative/other"}, destination_id="dest-other", label="o"
        )
        provide_destinations(bad)
        await cp.copy_now("test")
        provide_destinations(other)
        await cp.copy_now("test")  # dest-bad is no longer a target, dest-other is
        async with session_factory() as s:
            open_keys = {
                a.key: a.closed_by
                for a in await s.scalars(select(Alert).where(Alert.status == "open"))
            }
        assert open_keys == {"catalog:dest-other": None}
    finally:
        await cp.close()


def test_alert_actions_do_not_trigger_a_catalog_copy() -> None:
    assert not copier.is_config_change("alert.close", "success")
    assert not copier.is_config_change("alerts.purge", "success")
    assert copier.is_config_change("alert_channel.create", "success")
