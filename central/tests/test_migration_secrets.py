# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""Secrets of a migration (P17, phase 2), with the scanner and the crawl of the secrets suite
(``test_secrets_suite.py``): a switch undone because the stack is not healthy, a second one that
succeeds, and the confirmation, through Portainer and through the agent. After the undone switch
and after the good one each GET route of the OpenAPI document is read as admin and as observer,
the migration's page, list and arrival nodes included. The definition values, the repository
password, the Portainer key and the account secrets reach their consumers and appear nowhere
else. Every value is invented."""

import logging
from contextlib import ExitStack
from typing import Any

import pytest
from sqlalchemy import select

from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_operations import BackupCopy
from ferryway_central.notify.backup_hooks import AlertBackupHooks
from ferryway_central.notify.migration_hooks import AlertMigrationHooks
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests import secrets_fixtures as sx
from tests.agents import wait_until
from tests.leak_scan import Canaries, Recorder, Scan
from tests.migration_fixtures import arrival_check, remove_answer
from tests.restore_fixtures import default_answer
from tests.stage6 import READS, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    _unhealthy,
    accept_all,
    c,
    env,
    post_pumping,
    pump,
    switched,
)
from tests.test_migration_review import LABEL, OPTION, with_network
from tests.test_migration_safety import (  # noqa: F401  (fixtures)
    PORTAINER_API_KEY,
    CreatingPortainer,
    _not_healthy_check,
    portainer,
)
from tests.test_secrets_suite import (
    ACCOUNT_RULES,
    add_admin,
    collect_common,
    crawl_both,
    observer,
)

# GET routes this flow has no ids for: no round, no restore, and no open alert (the notices of a
# migration are born closed: read by get_all).
UNREACHED = {
    "/api/v1/alerts/{alert_id}",
    "/api/v1/restores/{restore_id}",
    "/api/v1/schedule-runs/{run_id}",
    "/api/v1/schedules/{schedule_id}",
    "/api/v1/schedules/{schedule_id}/runs",
}


@pytest.mark.parametrize("route", ["portainer", "agent"])
def test_migration_secrets(
    capfd: pytest.CaptureFixture[str],
    env: Env,
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    request: pytest.FixtureRequest,
    route: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    # Two records per database call, with the values the scan reads in the tables anyway: tens
    # of thousands of lines that slow the flow down.
    caplog.set_level(logging.INFO, logger="aiosqlite")
    client = env.client
    runtime = runtime_of(client)
    # The real alert hooks (the fixture records them instead), so alert rows and texts exist.
    runtime.migration_alerts = AlertMigrationHooks(runtime.session_factory)
    runtime.backup_alerts = AlertBackupHooks(runtime.session_factory)
    # The instance answers on both routes; only the fixture makes the stack a Portainer one.
    if route == "portainer":
        fake = request.getfixturevalue("portainer")
    else:
        fake = CreatingPortainer()
        fake.fake.key = PORTAINER_API_KEY
        runtime.portainer.transport = fake.transport  # type: ignore[union-attr]
    healthy = False

    # What node B reports follows what happened there: the stack created (by Portainer, before
    # the health check), then removed by the rollback.
    def start(op: pb.Operation) -> pb.OperationResult | None:
        n.b.inventory = fx.default_inventory(inventory_id="inv-b-started")
        return default_answer(op) if healthy else _not_healthy_check(op)

    def remove(op: pb.Operation) -> pb.OperationResult:
        n.b.inventory = fx.inventory([], inventory_id="inv-b-removed")
        return remove_answer(op)

    def recreate(op: pb.Operation) -> pb.OperationResult | None:
        return default_answer(op) if healthy else _unhealthy(op)

    def check(op: pb.Operation) -> pb.OperationResult:
        # An image the new node cannot download travels through the repository.
        return arrival_check(op, pullable=False)

    canaries = Canaries()
    canaries.add("definition_value", *sx.ALL)
    canaries.add("portainer_key", PORTAINER_API_KEY)
    canaries.add("network_setting", LABEL, OPTION)
    add_admin(canaries, client, env.admin)
    rec = Recorder()
    rec.attach(client)

    def get_all(obs: Any, mid: str, state: str, *, crawl: bool = True) -> None:
        """Every GET route at this stop, the migration's own as the user of each role."""
        assert env.get(mid)["state"] == state
        if crawl:
            crawl_both(client, obs, unreached=UNREACHED)
        for who in (client, obs):
            r = who.get(f"/api/v1/migrations/{mid}")
            assert r.status_code == 200 and r.json()["state"] == state
            assert [m["id"] for m in who.get("/api/v1/migrations").json()["items"]] == [mid]
            notices = who.get("/api/v1/alerts", params={"state": "closed"}).json()["items"]
            assert "migration_rolled_back" in {a["event"] for a in notices}
            assert all(who.get(f"/api/v1/alerts/{a['id']}").status_code == 200 for a in notices)
        r = client.get("/api/v1/migrations/targets", params={"stack_id": env.stack_id()})
        assert r.status_code == 200 and r.json()["targets"]

    with ExitStack() as stack:
        answers = {"stack.start": start, "restore.stack.recreate": recreate}
        source = {"migration.source.check": with_network}
        answers = {**answers, "migration.check": check, "stack.remove": remove}
        n = Nodes(env, stack, a=source, b=answers)
        assert runtime.keys is not None
        password = runtime.keys.repository_password(env.rows(select(BackupCopy.repository_id))[0])
        canaries.add("repository_password", password)
        for node in (n.na, n.nb):
            canaries.add_binary(
                "node_private_key", node.key.private_numbers().private_value.to_bytes(32)
            )
        obs = stack.enter_context(observer(client, env.c, env.admin, rec, canaries))

        mid = switched(env, n)
        # The alert is written after the state, in its own transaction.
        wait_until(
            lambda: "migration_rolled_back" in {a.event for a in env.rows(select(Alert))}, 10
        )
        get_all(obs, mid, "rolled_back")
        healthy = True
        accept_all(env, mid)
        r = client.post(
            f"/api/v1/migrations/{mid}/switch", json={"name": "example"}, headers=env.up()
        )
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
        get_all(obs, mid, "pending_confirmation")
        r = post_pumping(env, n.agents, f"/api/v1/migrations/{mid}/confirm", {"name": "example"})
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "closed", 40)
        get_all(obs, mid, "closed", crawl=False)

        # Each secret reached the one that needs it.
        assert n.a.of_type("migration.copy") and n.a.of_type("image.export")
        for op in n.a.of_type("migration.copy"):
            assert op.migration_copy.backup.repository_password == password
        for op in n.a.of_type("image.export"):
            assert op.image_export.repository.password == password
        for op in n.b.of_type("image.import"):
            assert op.image_import.repository.password == password
        for op in n.b.of_type("restore.data"):
            assert op.restore_data.repository.password == password
        if route == "portainer":
            assert [m["env"][0]["value"] for m in fake.created] == [sx.PORTAINER_ENV_SECRET] * 2
        else:
            # The definition travels in the repository: the frame carries its password only.
            frames = n.b.of_type("restore.stack.recreate")
            assert len(frames) == 2 and fake.posts == 0
            for op in frames:
                assert op.restore_stack_recreate.repository.password == password
        # The central holds the definition values: only a step-up code shows them.
        reads = b"".join(result.SerializeToString() for result in READS.values())
        assert all(v.encode() in reads for v in (sx.INLINE_SECRET, sx.DOTENV_SECRET))

    scan = Scan(canaries)
    collect_common(scan, client, database_url, caplog, capfd, rec)
    scan.assert_clean(ACCOUNT_RULES)
