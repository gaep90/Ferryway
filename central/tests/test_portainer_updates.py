# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""Portainer's Git updates of a stack that is moved (design of the phase 2 routes, 1.3): paused
before the stop, put back where the stack ends up, whatever happens in between; nothing is
stopped when they cannot be paused. Every value is invented."""

import copy
import json
import logging
from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import delete, select, update

from ferryway_central.db.models import AuditEntry, Operation
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.db.models_restore import StackKeyClaim
from ferryway_central.portainer import updates
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import migration_seed
from tests.fake_portainer import WEBHOOK, stack_record
from tests.migration_fixtures import snap
from tests.migration_seed import go_on, seed, seed_running
from tests.moving_fixtures import World
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import Env, c, env, pump  # noqa: F401  (fixtures)
from tests.test_migration_routes import change, confirmed, second_instance

LINES = pytest.mark.parametrize("version", ["2.39.9", "2.45.5"])


def fail_data(op: pb.Operation) -> pb.OperationResult:
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_FAILED,
        restore_data=pb.RestoreDataResult(failure=pb.RESTORE_FAILURE_RESTIC),
    )


def settled(env: Env, w: World, mid: str, state: str, updates_state: str | None) -> StackMigration:
    pump(
        w.n.agents,
        lambda: env.state(mid) == state and w.row(mid).updates_state == updates_state,
        40,
    )
    return w.row(mid)


@LINES
def test_paused_before_the_stop_and_put_back_by_a_rollback(env: Env, version: str) -> None:
    with ExitStack() as stack:
        w = World(env, stack, version=version, interval="5m")
        w.p.source_interval = "5m" if w.p.new_line else None
        before = copy.deepcopy(w.record)
        stop = w.n.a.answers["stack.stop"]

        def stopped(op: pb.Operation) -> Any:
            answer = stop(op)
            # A push, the webhook and the polling while the stack is held: nothing starts.
            assert w.p.webhook() == 404
            w.p.poll()
            assert w.runs_on == set(), w.log
            return answer

        w.n.a.answers["stack.stop"] = stopped
        w.n.b.answers["restore.data"] = fail_data
        mid = seed_running(env, w.n, "updates", **w.seeded())
        go_on(env, mid)
        row = settled(env, w, mid, "rolled_back", "restored")
        assert w.runs_on == {1} and w.log.index("stack.stop@1") >= 0
        assert row.origin_auto_update is None
        after = w.record
        for key in ("Env", "GitConfig", "Status", "EndpointId", "ResourceControl"):
            assert after[key] == before[key], key
        for key in ("Webhook", "Interval", "ForcePullImage"):
            assert after["AutoUpdate"][key] == before["AutoUpdate"][key], key
        assert w.p.webhook() == 204
        body = env.get(mid)
        assert body["updates"] == {"state": "restored", "kinds": ["webhook", "polling"]}
        assert next(s for s in body["steps"] if s["name"] == "updates")["state"] == "done"


@LINES
@pytest.mark.parametrize("fault", ["git", "associate", "down", "deploying"])
def test_nothing_is_stopped_when_they_cannot_be_paused(
    env: Env, version: str, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updates, "DEPLOY_WAIT", timedelta(seconds=2))
    with ExitStack() as stack:
        w = World(env, stack, version=version)
        if fault == "git":
            w.p.git_status = 500
        elif fault == "associate":
            w.p.associate_status = 500
        elif fault == "deploying":
            w.record["Status"] = 3
        else:
            w.p.fake.down = True
        mid = seed_running(env, w.n, "updates", **w.seeded())
        go_on(env, mid)
        pump(w.n.agents, lambda: env.state(mid) == "precopied", 40)
        body = env.get(mid)
        assert (body["failure_reason"], body["failure_step"]) == (
            "updates_not_suspended",
            "updates",
        )
        assert not w.n.a.of_type("stack.stop") and w.runs_on == {1}
        w.p.git_status = w.p.associate_status = 200
        w.p.fake.down = False
        if fault == "deploying":
            w.record["Status"] = 1
        env.c.advance(seconds=121)
        pump(
            w.n.agents,
            lambda: w.row(mid).updates_state in (None, "restored"),
            40,
        )
        assert w.record["AutoUpdate"]["Webhook"] == WEBHOOK and w.record["Status"] == 1


def test_a_proxys_404_is_not_a_stack_that_is_gone(env: Env) -> None:
    """Taken for a deleted stack, nothing would be paused and Portainer, once back, could start
    the old stack next to the new one; at the end its settings would be thrown away."""
    with ExitStack() as stack:
        w = World(env, stack)
        w.proxied(404)
        mid = seed_running(env, w.n, "updates", **w.seeded())
        go_on(env, mid)
        pump(w.n.agents, lambda: env.state(mid) == "precopied", 40)
        assert env.get(mid)["failure_reason"] == "updates_not_suspended"
        assert not w.n.a.of_type("stack.stop") and w.runs_on == {1}


def test_a_proxys_404_does_not_drop_the_settings_to_put_back(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed(env, w.n, "precopied", **w.seeded())
        suspended(env, w, mid)
        w.proxied(404)
        pump(w.n.agents, lambda: w.row(mid).updates_state != "suspended", 20)
        pump(
            w.n.agents,
            lambda: bool(((w.row(mid).result or {}).get("updates") or {}).get("next_try")),
            20,
        )
        assert w.row(mid).updates_state == "restore_pending"
        w.direct()
        r = env.client.post(f"/api/v1/migrations/{mid}/portainer-retry")
        assert r.status_code == 202, r.text
        pump(w.n.agents, lambda: w.row(mid).updates_state == "restored", 20)
        assert w.p.webhook() == 204


@pytest.mark.parametrize("status", [404, 502, 503, 504])
def test_a_proxy_that_answers_for_portainer_before_the_create_is_asked_again(
    env: Env, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(updates, "SILENT_PAUSE", 0.1)
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed_running(env, w.n, "recreate", **w.seeded())
        w.p.running = set()
        w._show(1)
        suspended(env, w, mid)
        w.proxied(status, answers=3)
        go_on(env, mid)
        pump(w.n.agents, lambda: env.state(mid) not in ("switching", "rolling_back"), 40)
        assert env.state(mid) == "pending_confirmation", env.get(mid)
        assert w.runs_on == {2}


def test_a_restart_in_the_pause_stops_nothing_and_puts_back(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed_running(env, w.n, "updates", **w.seeded())
        migrations = runtime_of(env.client).migrations
        assert migrations is not None

        async def pause_then_restart() -> None:
            assert await updates.suspend(
                migrations.runtime,
                StackMigration,
                UUID(mid),
                node_id=UUID(w.n.na.node_id),
                instance=w.instance,
                stack_id=5,
                key="compose:example",
                pause=migrations._pause,
            )
            await migrations.recover()

        call(env.client, pause_then_restart)
        assert w.row(mid).updates_state == "suspended" and w.p.webhook() == 404
        go_on(env, mid)
        settled(env, w, mid, "precopied", "restored")
        assert env.get(mid)["failure_reason"] == "central_restarted"
        assert not w.n.a.of_type("stack.stop") and w.record["Status"] == 1


def suspended(env: Env, w: World, mid: str, state: str = "suspended") -> None:
    """The row and Portainer as after the pause."""
    migrations = runtime_of(env.client).migrations
    assert migrations is not None

    async def go() -> None:
        assert await updates.suspend(
            migrations.runtime,
            StackMigration,
            UUID(mid),
            node_id=UUID(w.n.na.node_id),
            instance=w.instance,
            stack_id=5,
            key="compose:example",
            pause=migrations._pause,
        )
        async with migrations.runtime.session_factory() as db:
            await db.execute(
                update(StackMigration)
                .where(StackMigration.id == UUID(mid))
                .values(updates_state=state)
            )
            await db.commit()

    call(env.client, go)


def test_a_portainer_that_is_away_is_asked_again(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed(env, w.n, "precopied", **w.seeded())
        suspended(env, w, mid)
        w.p.fake.down = True
        pump(w.n.agents, lambda: w.row(mid).updates_state == "restore_pending", 20)
        pump(
            w.n.agents,
            lambda: bool(((w.row(mid).result or {}).get("updates") or {}).get("next_try")),
            20,
        )
        assert env.get(mid)["updates"] == {"state": "restore_pending", "kinds": ["webhook"]}
        w.p.fake.down = False
        r = env.client.post(f"/api/v1/migrations/{mid}/portainer-retry")
        assert r.status_code == 202, r.text
        pump(w.n.agents, lambda: w.row(mid).updates_state == "restored", 20)
        assert w.p.webhook() == 204


def test_paused_until_the_confirmation_then_dropped_with_the_old_stack(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed(env, w.n, **w.seeded())
        w.p.running = {(5, 2)}
        suspended(env, w, mid)
        assert w.p.webhook() == 404
        confirmed(env, w.n, mid)
        row = settled(env, w, mid, "closed", "dropped")
        assert row.origin_auto_update is None and w.p.deleted == [5]


def test_an_inactive_stack_stays_inactive(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        w.record["Status"] = 2
        mid = seed(env, w.n, "precopied", **w.seeded())
        suspended(env, w, mid)
        settled(env, w, mid, "precopied", "restored")
        assert w.record["Status"] == 2 and w.record["AutoUpdate"]["Webhook"] == WEBHOOK


def test_a_new_switch_does_not_lose_settings_still_to_put_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The earlier migration's settings go back first; the new one saves them again."""
    with ExitStack() as stack:
        w = World(env, stack)
        first = seed(env, w.n, "cancelled", **w.seeded())
        suspended(env, w, first)
        w.p.fake.down = True
        pump(w.n.agents, lambda: w.row(first).updates_state == "restore_pending", 20)
        change(env, delete(StackKeyClaim))
        monkeypatch.setattr(migration_seed, "FINAL_SNAPSHOT", snap("second"))
        second = seed_running(env, w.n, "updates", **w.seeded())
        go_on(env, second)
        pump(w.n.agents, lambda: env.state(second) == "precopied", 40)
        assert env.get(second)["failure_reason"] == "updates_not_suspended"
        w.p.fake.down = False
        change(
            env,
            update(StackMigration).where(StackMigration.id == UUID(second)).values(state="failed"),
        )
        change(env, delete(StackKeyClaim))
        monkeypatch.setattr(migration_seed, "FINAL_SNAPSHOT", snap("third"))
        third = seed_running(env, w.n, "updates", **w.seeded())
        w.n.b.answers["restore.data"] = fail_data
        go_on(env, third)
        settled(env, w, third, "rolled_back", "restored")
        assert w.row(first).updates_state == "restored"
        assert w.record["AutoUpdate"]["Webhook"] == WEBHOOK and w.runs_on == {1}


@pytest.mark.parametrize("works", [True, False])
def test_a_late_redeploy_that_wrote_them_again_is_seen_before_the_create(
    env: Env, works: bool
) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed_running(env, w.n, "recreate", **w.seeded())
        w.p.running = set()
        w._show(1)
        suspended(env, w, mid)
        w.record["AutoUpdate"] = {"Webhook": WEBHOOK, "Interval": ""}
        w.record["Status"] = 1
        w.p.git_status = 200 if works else 500
        go_on(env, mid)
        if works:
            pump(w.n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
            assert w.p.webhook() == 404 and w.runs_on == {2}
            assert w.row(mid).updates_state == "suspended"
        else:
            pump(w.n.agents, lambda: env.state(mid) == "rolled_back", 40)
            assert env.get(mid)["failure_reason"] == "updates_not_suspended"
            assert w.runs_on == {1} and not w.n.b.of_type("restore.stack.recreate")


def test_the_webhook_id_is_sealed_and_never_shown(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with ExitStack() as stack:
        w = World(env, stack)
        w.n.b.answers["restore.data"] = fail_data
        mid = seed_running(env, w.n, "updates", **w.seeded())
        sealed: list[bytes] = []
        stop = w.n.a.answers["stack.stop"]

        def stopped(op: pb.Operation) -> Any:
            sealed.append(w.row(mid).origin_auto_update or b"")
            return stop(op)

        w.n.a.answers["stack.stop"] = stopped
        go_on(env, mid)
        settled(env, w, mid, "rolled_back", "restored")
        assert sealed[0] and WEBHOOK.encode() not in sealed[0]
        texts = [
            caplog.text,
            json.dumps(env.get(mid)),
            repr([(e.action, e.detail) for e in env.rows(select(AuditEntry))]),
            repr([(o.params, o.result) for o in env.rows(select(Operation))]),
            repr([r.result for r in env.rows(select(StackMigration))]),
        ]
        assert not [t for t in texts if WEBHOOK in t]


def test_a_stack_without_updates_is_left_alone(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack, git=False)
        mid = seed_running(env, w.n, "updates", **w.seeded())
        w.n.b.answers["restore.data"] = fail_data
        go_on(env, mid)
        settled(env, w, mid, "rolled_back", None)
        assert w.p.calls == [] and env.get(mid)["updates"] is None


@pytest.mark.parametrize("back", [True, False])
def test_a_portainer_silent_before_the_create_is_not_a_yes(
    env: Env, monkeypatch: pytest.MonkeyPatch, back: bool
) -> None:
    monkeypatch.setattr(updates, "SILENT_PAUSE", 0.2)
    monkeypatch.setattr(updates, "SILENT", timedelta(seconds=20 if back else 1))
    with ExitStack() as stack:
        w = World(env, stack)
        mid = seed_running(env, w.n, "recreate", **w.seeded())
        w.p.running = set()
        w._show(1)
        suspended(env, w, mid)
        w.p.fake.down = True
        asked = len(w.p.fake.requests)
        go_on(env, mid)
        if back:
            pump(w.n.agents, lambda: len(w.p.fake.requests) > asked + 2, 20)
            w.p.fake.down = False
            pump(w.n.agents, lambda: env.state(mid) == "pending_confirmation", 40)
            assert w.runs_on == {2}
        else:
            pump(w.n.agents, lambda: env.state(mid) == "rolled_back", 40)
            assert env.get(mid)["failure_reason"] == "portainer_unavailable"
            assert w.runs_on == {1} and not w.n.b.of_type("restore.stack.recreate")


def test_another_instance_is_not_asked_to_pause(env: Env) -> None:
    with ExitStack() as stack:
        w = World(env, stack)
        other = second_instance(env, w.p, w.n.na)
        other.fake.stacks = [stack_record(5, "example", 1)]
        mid = seed_running(env, w.n, "updates", **w.seeded())
        go_on(env, mid)
        pump(w.n.agents, lambda: env.state(mid) == "precopied", 40)
        assert env.get(mid)["failure_reason"] == "updates_not_suspended"
        assert w.runs_on == {1} and w.p.calls == [] and other.fake.requests == []
