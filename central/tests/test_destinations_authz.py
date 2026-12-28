"""The data permission endpoint with real rows: enrolled nodes, a destination, repositories,
operations in progress and their grants (created by the production function, no test route).

Closes at the permission layer: P9 (a node never reaches another node's repository), P8 (no
delete but a lock's, no overwrite of config, no repository creation), P3 data part (revoking a
node through the API ends its grants at once), restore grants read-only, the grant lifecycle
(ended with the operation; kept while the outcome is unknown, until it expires) and the
exclusion between grants and maintenance."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select

from ferryway_central.agent_api import HEADER_PROXY_AUTH
from ferryway_central.db.models import AuditEntry, OperationStatus
from ferryway_central.db.models_destinations import DataGrant, GrantMode
from ferryway_central.destinations import grants, repositories
from ferryway_central.destinations.authz import HEADER_METHOD, HEADER_URI
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.operations import store
from tests.agents import EnrolledNode, add_node, identity
from tests.destinations_fixtures import (
    Env,
    add_stack,
    central,
    create_destination,
    local_form,
    ready_repository,
    start_operation,
    without_backup_sweep,
)
from tests.helpers import Clock, install_clock, session_of, step_up

H = "ab" * 32


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


class World:
    def __init__(self, env: Env) -> None:
        self.env = env
        self.dest = create_destination(env, local_form(env.work / "nas"))["id"]
        self.a = add_node(env.client, env.agent, env.c, env.admin, "node-a")
        self.b = add_node(env.client, env.agent, env.c, env.admin, "node-b")
        self.stack_a = add_stack(env, self.a.node_id, "app-a")
        self.stack_b = add_stack(env, self.b.node_id, "app-b")
        self.repo_a = ready_repository(env, self.stack_a, self.dest)
        self.repo_b = ready_repository(env, self.stack_b, self.dest)

    def ask(
        self,
        node: EnrolledNode | None,
        method: str,
        path: str,
        repo: UUID | None = None,
        dest: str | None = None,
    ) -> int:
        uri = f"/repo/{dest or self.dest}/{repo or self.repo_a}/{path}"
        headers = {**identity(node.fingerprint if node else None)}
        headers[HEADER_METHOD] = method
        headers[HEADER_URI] = uri
        r = self.env.agent.get("/agent/v1/data-authz", headers=headers)
        assert r.content == b""
        return r.status_code

    def grant(self, grant_id: UUID) -> DataGrant:
        with session_of(self.env.client) as db:
            (row,) = db(select(DataGrant).where(DataGrant.id == grant_id))
        return row  # type: ignore[no-any-return]


@pytest.fixture
def w(
    tmp_path: Path,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    c: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[World]:
    without_backup_sweep(monkeypatch)
    with central(tmp_path, database_url, caplog, c) as env:
        yield World(env)


def test_no_operation_no_access(w: World) -> None:
    assert w.ask(w.a, "GET", "config") == 403
    assert w.ask(w.a, "HEAD", "config") == 403


def test_write_grant_and_p8_p9(w: World) -> None:
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    assert w.ask(w.a, "HEAD", "config") == 204
    assert w.ask(w.a, "GET", "config") == 204
    assert w.ask(w.a, "GET", "data/") == 204
    assert w.ask(w.a, "POST", f"data/{H}") == 204
    assert w.ask(w.a, "POST", f"locks/{H}") == 204
    assert w.ask(w.a, "DELETE", f"locks/{H}") == 204
    # P8: no delete but a lock's; no config overwrite; no repository creation.
    assert w.ask(w.a, "DELETE", f"snapshots/{H}") == 403
    assert w.ask(w.a, "DELETE", f"data/{H}") == 403
    assert w.ask(w.a, "DELETE", f"index/{H}") == 403
    assert w.ask(w.a, "DELETE", f"keys/{H}") == 403
    assert w.ask(w.a, "POST", f"keys/{H}") == 403  # a backup never adds a key file
    assert w.ask(w.a, "POST", "config") == 403
    assert w.ask(w.a, "POST", "?create=true") == 403
    assert w.ask(w.a, "PUT", f"data/{H}") == 403
    # P9: node B, with nothing in progress, reaches neither repository; node A never B's.
    assert w.ask(w.b, "GET", "config") == 403
    assert w.ask(w.a, "GET", "config", repo=w.repo_b) == 403
    start_operation(w.env, w.b.node_id, w.stack_b, w.repo_b)
    assert w.ask(w.b, "GET", "config", repo=w.repo_b) == 204
    assert w.ask(w.b, "GET", "config", repo=w.repo_a) == 403
    assert w.ask(w.a, "GET", "config", repo=w.repo_b) == 403
    # The right repository under another destination id is refused.
    other = create_destination(w.env, local_form(w.env.work / "nas2", name="nas-2"))["id"]
    assert w.ask(w.a, "GET", "config", dest=other) == 403
    # No certificate, or an unknown one.
    assert w.ask(None, "GET", "config") == 403
    fake = EnrolledNode("x", "x", w.a.key, w.a.cert_pem, "cd" * 32)
    assert w.ask(fake, "GET", "config") == 403


@pytest.mark.parametrize(
    "path",
    [
        f"../{'0' * 8}/config",
        "%2e%2e/config",
        "data/../../catalog/config",
        "/config",
        "config?x=1",
        "catalog/config",
    ],
)
def test_path_tricks(w: World, path: str) -> None:
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    assert w.ask(w.a, "GET", path) == 403


def test_without_the_proxy_secret_everything_is_refused(w: World) -> None:
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    headers = {
        **identity(w.a.fingerprint),
        HEADER_METHOD: "GET",
        HEADER_URI: f"/repo/{w.dest}/{w.repo_a}/config",
        HEADER_PROXY_AUTH: "forged",
    }
    assert w.env.agent.get("/agent/v1/data-authz", headers=headers).status_code == 403
    # The public application does not serve the route at all.
    assert w.env.client.get("/agent/v1/data-authz", headers=headers).status_code == 404


def test_restore_grant_is_read_only(w: World) -> None:
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a, GrantMode.READ)
    assert w.ask(w.a, "GET", f"data/{H}") == 204
    assert w.ask(w.a, "HEAD", "config") == 204
    assert w.ask(w.a, "POST", f"locks/{H}") == 403  # so the node runs restic --no-lock
    assert w.ask(w.a, "POST", f"data/{H}") == 403
    assert w.ask(w.a, "DELETE", f"locks/{H}") == 403


def test_grant_ends_with_the_operation(w: World) -> None:
    op, grant = start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    assert w.ask(w.a, "GET", "config") == 204
    assert w.env.call(store.finish, w.env.runtime, op, None, OperationStatus.SUCCEEDED, None)
    assert w.ask(w.a, "GET", "config") == 403
    row = w.grant(grant)
    assert row.ended_at is not None and row.end_reason == "finished"
    op, grant = start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    w.env.call(store.finish, w.env.runtime, op, None, OperationStatus.CANCELLED, None)
    assert w.grant(grant).end_reason == "cancelled"
    assert w.ask(w.a, "GET", "config") == 403


def test_unknown_outcome_keeps_the_grant_until_it_expires(w: World) -> None:
    op, grant = start_operation(
        w.env, w.a.node_id, w.stack_a, w.repo_a, deadline=timedelta(minutes=30)
    )
    w.env.call(store.finish, w.env.runtime, op, None, OperationStatus.UNKNOWN, "node_disconnected")
    assert w.grant(grant).ended_at is None
    assert w.ask(w.a, "POST", f"data/{H}") == 204
    w.env.c.advance(minutes=39)
    assert w.ask(w.a, "POST", f"data/{H}") == 204
    w.env.c.advance(minutes=2)  # deadline + 10 minutes passed
    assert w.ask(w.a, "POST", f"data/{H}") == 403


def test_pending_operation_has_no_access(w: World) -> None:
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a, status=OperationStatus.PENDING)
    assert w.ask(w.a, "GET", "config") == 403


def test_p3_revoke_ends_grants_at_once(w: World) -> None:
    op, grant = start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    assert w.ask(w.a, "POST", f"data/{H}") == 204
    r = w.env.client.post(
        f"/api/v1/nodes/{w.a.node_id}/revoke",
        json={"name": "node-a"},
        headers=step_up(w.env.c, w.env.admin.secret),
    )
    assert r.status_code == 200, r.text
    assert w.ask(w.a, "POST", f"data/{H}") == 403
    assert w.ask(w.a, "GET", "config") == 403
    row = w.grant(grant)
    assert row.end_reason == "revoked"
    with session_of(w.env.client) as db:
        entries = db(select(AuditEntry).where(AuditEntry.action == "data_grant.end_revoked"))
    assert entries[-1].detail == {"operation": str(op), "repository": str(w.repo_a)}


def test_disabled_destination_refuses(w: World) -> None:
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    # In use: the destination cannot be changed or disabled while the grant is in force.
    r = w.env.client.patch(
        f"/api/v1/destinations/{w.dest}",
        json={"enabled": False},
        headers=step_up(w.env.c, w.env.admin.secret),
    )
    assert r.status_code == 409 and r.json()["code"] == "destination_in_use"
    assert "backup" in r.json()["detail"]


def test_grants_and_maintenance_exclude_each_other(w: World) -> None:
    op, _grant = start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)

    async def maintain() -> str:
        try:
            async with repositories.maintenance(w.env.runtime, w.repo_a):
                return "ran"
        except DestinationError as err:
            return err.code

    assert w.env.call(maintain) == "repository_busy"

    async def finish() -> bool:
        # The backup service's sweep may already have marked the unanswered operation
        # "outcome unknown" (no node answers it; seen under load): it ends from there too.
        return await store.transition(
            w.env.runtime,
            op,
            None,
            OperationStatus.SUCCEEDED,
            from_=(*store.OPEN, OperationStatus.UNKNOWN.value),
        )

    assert w.env.call(finish) is True

    async def grant_during_maintenance() -> str:
        async with repositories.maintenance(w.env.runtime, w.repo_a):
            try:
                async with grants.granting(w.repo_a):
                    return "granted"
            except DestinationError as err:
                return err.code

    assert w.env.call(grant_during_maintenance) == "repository_busy"


def test_grant_must_match_the_operation_stack(w: World) -> None:
    """A grant binds an operation to its own stack's repository only."""
    from ferryway_central.clock import utcnow
    from ferryway_central.db.models import Operation
    from ferryway_central.db.models_destinations import Repository

    async def go() -> str:
        async with w.env.runtime.session_factory() as db:
            op = Operation(
                type="backup",
                node_id=UUID(w.a.node_id),
                stack_id=w.stack_a,
                status="sent",
                requested_by="system",
                params={},
                deadline_at=utcnow(),
            )
            db.add(op)
            await db.flush()
            repo_b = await db.get(Repository, w.repo_b)
            assert repo_b is not None
            try:
                await grants.create(
                    db, operation=op, repository=repo_b, mode=GrantMode.WRITE, now=utcnow()
                )
            except DestinationError as err:
                return err.code
            return "created"

    assert w.env.call(go) == "grant_mismatch"


def test_check_failed_repository_still_accepts_grants(w: World) -> None:
    """A failed check marks the repository "to verify"; backups continue (specification)."""
    w.env.call(repositories.record_check, w.env.runtime, w.repo_a, False, "pack damaged")
    start_operation(w.env, w.a.node_id, w.stack_a, w.repo_a)
    assert w.ask(w.a, "GET", "config") == 204


def test_unknown_outcome_blocks_maintenance_after_the_grant_expired(w: World) -> None:
    """The block of an operation in "outcome unknown" stays until it is closed, also after
    its grant expired (specification: blocks kept until the agent reports or an admin
    closes the operation)."""
    from ferryway_central.clock import utcnow

    op, _grant = start_operation(
        w.env, w.a.node_id, w.stack_a, w.repo_a, deadline=timedelta(minutes=1)
    )
    w.env.call(store.finish, w.env.runtime, op, None, OperationStatus.UNKNOWN, "node_disconnected")
    w.env.c.advance(minutes=30)

    async def expire() -> int:
        async with w.env.runtime.session_factory() as db:
            n = await grants.expire(db, utcnow())
            await db.commit()
            return n

    assert w.env.call(expire) == 1
    assert w.ask(w.a, "GET", "config") == 403

    async def maintain() -> str:
        try:
            async with repositories.maintenance(w.env.runtime, w.repo_a):
                return "ran"
        except DestinationError as err:
            return err.code

    assert w.env.call(maintain) == "repository_busy"
    closed = w.env.call(
        lambda: store.transition(
            w.env.runtime,
            op,
            None,
            OperationStatus.FAILED,
            from_=(OperationStatus.UNKNOWN.value,),
            detail="closed by an administrator",
        )
    )
    assert closed
    assert w.env.call(maintain) == "ran"


def _try_grant(
    w: World, node_id: str, stack_id: UUID, repo_id: UUID, type_: str, mode: GrantMode
) -> str:
    from ferryway_central.clock import utcnow
    from ferryway_central.db.models import Operation
    from ferryway_central.db.models_destinations import Repository

    async def go() -> str:
        async with w.env.runtime.session_factory() as db:
            op = Operation(
                type=type_,
                node_id=UUID(node_id),
                stack_id=stack_id,
                status="sent",
                requested_by="system",
                params={},
                deadline_at=utcnow() + timedelta(hours=1),
            )
            db.add(op)
            await db.flush()
            repo = await db.get(Repository, repo_id)
            assert repo is not None
            try:
                await grants.create(db, operation=op, repository=repo, mode=mode, now=utcnow())
            except DestinationError as err:
                return err.code
            return "created"

    result: str = w.env.call(go)
    return result


def test_grant_type_and_node_must_fit_the_mode(w: World) -> None:
    write, read = GrantMode.WRITE, GrantMode.READ
    # A write grant only for a backup, by the node of the repository's stack.
    assert _try_grant(w, w.a.node_id, w.stack_a, w.repo_a, "backup", write) == "created"
    assert _try_grant(w, w.b.node_id, w.stack_a, w.repo_a, "backup", write) == "grant_mismatch"
    restore = "restore.data"
    assert _try_grant(w, w.a.node_id, w.stack_a, w.repo_a, restore, write) == "grant_mismatch"
    # Read: a restore may run on another node (migration target, test node); a backup or an
    # operation that does not use a repository may not hold a read grant.
    assert _try_grant(w, w.b.node_id, w.stack_a, w.repo_a, "restore.data", read) == "created"
    assert _try_grant(w, w.a.node_id, w.stack_a, w.repo_a, "backup", read) == "grant_mismatch"
    # Stage 10: the restore parent and the children that never read the repository.
    for type_ in (
        "inventory",
        "definition.read",
        "stack.size",
        "restore",
        "stack.stop",
        "stack.start",
        "restore.volume.create",
    ):
        assert _try_grant(w, w.a.node_id, w.stack_a, w.repo_a, type_, read) == "grant_mismatch"
