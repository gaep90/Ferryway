# ruff: noqa: F811  (the flow tests' fixtures are imported by name)
"""What a migration finds on the new node of its own (an earlier attempt, a pre-copy, a switch
that was undone), and which Portainer stack it deletes. Fake agents; every value is invented."""

from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select, update

from ferryway_central.clock import utcnow
from ferryway_central.db.models import AuditEntry, Operation, PortainerInstance
from ferryway_central.db.models_migration import StackMigration
from ferryway_central.ids import uuid7
from ferryway_central.migration import arrival as arrival_rules
from ferryway_central.migration import model as mm
from ferryway_central.migration.service import MigrationRefusedError
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests.arrival_fixtures import Arrival
from tests.fake_portainer import CreatingPortainer, stack_record
from tests.helpers import ADMIN_NAME, step_up
from tests.migration_fixtures import remove_answer
from tests.migration_seed import DATA, VOLUME, go_on, lose, seed, seed_running
from tests.stage6 import call, runtime_of
from tests.test_migration_flow import (  # noqa: F401  (fixtures)
    Env,
    Nodes,
    accept_all,
    c,
    env,
    post_pumping,
    pump,
    switched,
)
from tests.test_migration_safety import portainer  # noqa: F401  (fixture)

URL = "/api/v1/migrations"
LEDGER = [
    {"kind": "portainer_stack", "name": "example", "created": True, "filled": False, "at": ""},
    {"kind": "container", "name": "compose:example", "created": True, "filled": False, "at": ""},
]


def ended(env: Env, mid: str) -> bool:
    return env.state(mid) not in ("switching", "rolling_back", "precopying", "cleaning")


def rows_of(env: Env, mid: str) -> dict[str, dict[str, Any]]:
    return {f"{r['check']}.{r['outcome']}": r for r in env.get(mid)["checks"]}


def change(env: Env, mid: str, **values: Any) -> None:
    async def go() -> None:
        async with runtime_of(env.client).session_factory() as db:
            await db.execute(
                update(StackMigration).where(StackMigration.id == UUID(mid)).values(**values)
            )
            await db.commit()

    call(env.client, go)


# --- what an earlier attempt left (F11, F32, F36, F37) ----------------------------------------


def planned(env: Env, n: Nodes, start: Any) -> str:
    """The migration of ``start``'s answer, its checks done and its warnings accepted."""
    assert start.status_code == 201, start.text
    mid = str(start.json()["migration_id"])
    pump(n.agents, lambda: env.state(mid) == "ready", 30)
    accept_all(env, mid)
    return mid


def precopy(env: Env, n: Nodes, mid: str) -> str:
    r = env.client.post(f"{URL}/{mid}/precopy")
    assert r.status_code == 202, r.text
    pump(n.agents, lambda: env.state(mid) in ("precopied", "failed"), 40)
    return str(env.get(mid)["state"])


def first(env: Env, n: Nodes) -> str:
    body = {"stack_id": env.stack_id(), "target_node_id": n.nb.node_id}
    return planned(env, n, env.client.post(URL, json=body))


def again(env: Env, n: Nodes, mid: str) -> str:
    return planned(env, n, env.client.post(f"{URL}/{mid}/retry"))


def test_a_retry_writes_over_what_the_earlier_attempts_left(env: Env) -> None:
    """F11, F32: the first attempt stops halfway, the second fills everything and is cancelled,
    the third still knows both, through the whole chain."""
    arrival = Arrival()
    with ExitStack() as stack:
        n = Nodes(env, stack, b=arrival.answers)
        one = first(env, n)
        arrival.fail_after = 1
        assert precopy(env, n, one) == "failed"
        [written] = arrival.full
        assert written in {*env.get(one)["prepared"]["binds"], VOLUME}

        two = again(env, n, one)
        assert "names.taken" not in rows_of(env, two)
        assert "binds.not_empty" not in rows_of(env, two)
        assert precopy(env, n, two) == "precopied", env.get(two)["failure_reason"]
        assert arrival.full == {DATA, VOLUME}
        assert env.client.post(f"{URL}/{two}/cancel").status_code == 200

        three = again(env, n, two)
        found = rows_of(env, three)
        assert "names.earlier_attempt" in found and "binds.earlier_attempt" in found, found
        assert precopy(env, n, three) == "precopied", env.get(three)["failure_reason"]
        after = rows_of(env, three)
        assert "names.earlier_attempt" not in after, "taken over: its own from now on"
        assert "names.own" in after and "binds.own" in after


def test_a_retry_right_after_a_return_checks_what_the_stack_has(env: Env) -> None:
    """The stack has just changed node: until the node's next inventory the central knows none of
    its containers, volumes and folders. The checks looked at nothing, and the pre-copy met the
    folder left on the new node unannounced (e2e of 24 Dec: ``target_not_empty``)."""
    arrival = Arrival()

    def remove_there(op: pb.Operation) -> pb.OperationResult:
        for name in op.stack_remove.volumes:
            arrival.volumes.pop(name, None)
            arrival.full.discard(name)
        return remove_answer(op)

    with ExitStack() as stack:
        n = Nodes(env, stack, b={**arrival.answers, mm.TYPE_STACK_REMOVE: remove_there})
        mid = switched(env, n)
        back = {"name": "example", "copy_first": True}
        r = env.client.post(f"{URL}/{mid}/return", json=back, headers=env.up())
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.state(mid) == "returned", 40)
        assert remove(env, mid).status_code == 202
        pump(n.agents, lambda: env.get(mid)["children"][-1]["state"] == "succeeded", 20)
        assert arrival.full == {DATA}, "the folder stays, the volume is gone"

        two = planned(env, n, post_pumping(env, n.agents, f"{URL}/{mid}/retry", {}))
        [folder] = rows_of(env, two)["binds.earlier_attempt"]["params"]["items"]
        assert folder == DATA
        assert precopy(env, n, two) == "precopied", env.get(two)["failure_reason"]


def test_a_folder_somebody_filled_is_never_taken_over(env: Env) -> None:
    """The restore was refused because the folder had files in it: they are not Ferryway's."""
    arrival = Arrival()
    with ExitStack() as stack:
        n = Nodes(env, stack, b=arrival.answers)
        one = first(env, n)
        arrival.full.add(DATA)  # after the checks
        assert precopy(env, n, one) == "failed"
        assert not (env.get(one)["prepared"] or {}).get("binds")
        r = env.client.post(f"{URL}/{one}/retry")
        two = str(r.json()["migration_id"])
        pump(n.agents, lambda: env.state(two) == "ready", 30)
        assert rows_of(env, two)["binds.not_empty"]["params"]["items"] == [DATA]


def test_an_empty_volume_that_was_there_is_its_own_after_the_precopy(env: Env) -> None:
    """F37: it has no label of the migration, and the pre-copy filled it."""
    arrival = Arrival()
    arrival.volumes[VOLUME] = ""
    with ExitStack() as stack:
        n = Nodes(env, stack, b=arrival.answers)
        mid = first(env, n)
        assert "names.reusable" in rows_of(env, mid)
        assert precopy(env, n, mid) == "precopied"
        found = rows_of(env, mid)
        assert "names.taken" not in found and "names.own" in found


def test_a_folder_first_written_by_the_switch_is_its_own_after_the_undo(env: Env) -> None:
    """F36: written only in part, too. The next attempt is not blocked by it."""
    arrival = Arrival()
    arrival.fail_after = 1
    with ExitStack() as stack:
        n = Nodes(env, stack, b=arrival.answers)
        mid = seed_running(env, n, "data")
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("rolled_back", "data_failed")
        assert arrival.full == {DATA}
        assert (body["prepared"] or {}).get("binds") == [DATA]

        assert env.client.post(f"{URL}/{mid}/check").status_code == 202
        pump(n.agents, lambda: env.state(mid) == "rolled_back", 30)
        found = rows_of(env, mid)
        assert "binds.not_empty" not in found
        assert found["binds.own"]["params"]["items"] == [DATA]
        accept_all(env, mid)
        assert precopy(env, n, mid) == "precopied", env.get(mid)["failure_reason"]


# --- which Portainer stack is deleted (F7, F22, F24) ------------------------------------------


def instance(env: Env) -> UUID:
    found: UUID = env.rows(select(PortainerInstance))[0].id
    return found


def confirm(env: Env, n: Nodes, mid: str) -> dict[str, Any]:
    env.c.advance(seconds=31)
    r = post_pumping(env, n.agents, f"{URL}/{mid}/confirm", {"name": "example"})
    assert r.status_code == 202, r.text
    pump(n.agents, lambda: ended(env, mid), 40)
    return env.get(mid)


def test_the_cleanup_deletes_the_old_stack_and_no_other(
    env: Env, portainer: CreatingPortainer
) -> None:
    """F7: Portainer was installed again: the noted id is another stack's, and the old stack
    has another id."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(5, "unrelated", 1), stack_record(9, "example", 1)]
        mid = seed(env, n, origin_portainer_stack_id=5, origin_portainer_instance_id=instance(env))
        assert confirm(env, n, mid)["state"] == "closed"
        assert portainer.deleted == [9]


def test_the_cleanup_leaves_the_same_name_of_another_node(
    env: Env, portainer: CreatingPortainer
) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(5, "example", 2)]
        mid = seed(env, n, origin_portainer_stack_id=5, origin_portainer_instance_id=instance(env))
        assert confirm(env, n, mid)["state"] == "closed"
        assert portainer.deleted == []


def test_the_cleanup_does_not_choose_between_two_stacks_of_the_name(
    env: Env, portainer: CreatingPortainer
) -> None:
    """F7: neither is deleted, and the reason says so."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(8, "example", 1), stack_record(9, "Example", 1)]
        mid = seed(env, n, origin_portainer_stack_id=5, origin_portainer_instance_id=instance(env))
        env.c.advance(seconds=31)
        r = post_pumping(env, n.agents, f"{URL}/{mid}/confirm", {"name": "example"})
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: env.get(mid)["can"]["retry_cleanup"], 40)
        body = env.get(mid)
        assert (body["state"], body["failure_reason"]) == ("cleaning", "portainer_ambiguous")
        assert portainer.deleted == []
        assert not n.a.of_type("stack.remove")


def test_the_cleanup_leaves_a_stack_of_another_portainer(
    env: Env, portainer: CreatingPortainer
) -> None:
    """F22: the old node is managed by another instance now. Nothing is asked of it, the rest
    of the clean-up goes on, and what stays is listed."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(5, "example", 1)]
        mid = seed(env, n, origin_portainer_stack_id=5, origin_portainer_instance_id=uuid7())
        body = confirm(env, n, mid)
        assert body["state"] == "closed"
        assert portainer.deleted == []
        assert {"kind": "portainer_stack", "name": "example", "reason": "other_instance"} in body[
            "left"
        ]["kept"]


def left_there(env: Env, n: Nodes, **values: Any) -> str:
    """A migration that went back: its stack on the new node is still to be removed."""
    return seed(
        env,
        n,
        **{
            "state": "returned",
            "recreate_route": "portainer",
            "arrival_objects": LEDGER,
            "portainer_stack_id_created": 77,
            "result": {"portainer_name": "example", "portainer_instance_id": str(instance(env))},
            **values,
        },
    )


def remove(env: Env, mid: str, headers: dict[str, str] | None = None) -> Any:
    if headers is None:
        env.c.advance(seconds=31)
        headers = step_up(env.c, env.admin.secret)
    return env.client.post(
        f"{URL}/{mid}/remove-prepared", json={"name": "example"}, headers=headers
    )


def test_remove_what_was_left_leaves_the_stack_that_has_its_number_now(
    env: Env, portainer: CreatingPortainer
) -> None:
    """F7, on the new node."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(77, "unrelated", 2)]
        mid = left_there(env, n)
        r = remove(env, mid)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 30)
        assert portainer.deleted == []


def test_remove_what_was_left_asks_nothing_of_another_portainer(
    env: Env, portainer: CreatingPortainer, monkeypatch: Any
) -> None:
    """F22: a stack of the same number and name, on the Portainer the node is linked to now.
    Refused, nothing removed and no code spent; the same when the link changes just after the
    request was accepted."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(77, "example", 2)]
        mid = left_there(env, n, result={"portainer_instance_id": str(uuid7())})
        env.c.advance(seconds=31)
        headers = step_up(env.c, env.admin.secret)
        r = remove(env, mid, headers)
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "portainer_other_instance"

        real = arrival_rules.other_instance
        asked: list[bool] = []

        async def changed(*args: Any) -> bool:
            asked.append(await real(*args))
            return len(asked) > 1

        monkeypatch.setattr(arrival_rules, "other_instance", changed)
        r = remove(env, mid, headers)
        assert r.status_code == 202, r.text
        op_id = UUID(r.json()["operation_id"])

        def failure() -> str | None:
            [op] = env.rows(select(Operation).where(Operation.id == op_id))
            return op.failure_reason if op.status == "failed" else None

        pump(n.agents, lambda: failure() is not None, 30)
        assert failure() == "portainer_other_instance"
        assert portainer.deleted == []
        assert not n.b.of_type("stack.remove")
        assert env.get(mid)["prepared"]["portainer_stack"]


def test_a_refused_removal_deletes_nothing_and_spends_nothing(
    env: Env, portainer: CreatingPortainer, monkeypatch: Any
) -> None:
    """F24: the new node is away. The code is still good for the next request, and the deletion
    in Portainer is written down with who asked for it."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(77, "example", 2)]
        mid = left_there(env, n)
        away = lose(env, monkeypatch, n.nb.node_id, days=0.01)
        env.c.advance(seconds=31)
        headers = step_up(env.c, env.admin.secret)
        r = remove(env, mid, headers)
        assert (r.status_code, r.json()["code"]) == (409, "arrival_unreachable")
        assert portainer.deleted == []
        away.clear()
        r = remove(env, mid, headers)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 30)
        assert portainer.deleted == [77]
        [entry] = env.rows(
            select(AuditEntry).where(AuditEntry.action == "migration.portainer_deleted")
        )
        assert entry.actor_name == ADMIN_NAME
        assert entry.ip


def test_a_removal_portainer_refuses_ends_failed_with_nothing_removed(
    env: Env, portainer: CreatingPortainer
) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(77, "example", 2)]
        portainer.delete_error = True
        mid = left_there(env, n)
        r = remove(env, mid)
        assert r.status_code == 202, r.text
        op_id = UUID(r.json()["operation_id"])

        def done() -> Any:
            [op] = env.rows(select(Operation).where(Operation.id == op_id))
            return op if op.status == "failed" else None

        pump(n.agents, done, 30)
        assert done().failure_reason == "portainer_unavailable"
        assert not n.b.of_type("stack.remove")
        body = env.get(mid)
        assert body["prepared"]["portainer_stack"] and body["can"]["remove_prepared"]
        portainer.delete_error = False
        assert remove(env, mid).status_code == 202
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 30)
        assert portainer.deleted == [77]


def test_only_networks_the_migration_created_are_removed(env: Env) -> None:
    """F18: one that was already there belongs to somebody else."""
    ledger = [
        {"kind": "network", "name": "made-example", "created": True, "filled": False, "at": ""},
        {"kind": "network", "name": "found-example", "created": False, "filled": False, "at": ""},
    ]
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n, state="returned", arrival_objects=ledger)
        r = remove(env, mid)
        assert r.status_code == 202, r.text
        pump(n.agents, lambda: bool(n.b.of_type("stack.remove")), 30)
        [op] = n.b.of_type("stack.remove")
        assert list(op.stack_remove.networks) == ["made-example"]


def test_the_undo_deletes_nothing_in_another_portainer(
    env: Env, portainer: CreatingPortainer
) -> None:
    """The stack of this switch may start again there: the old one is not started."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(77, "example", 2)]
        mid = seed_running(
            env,
            n,
            "health",
            bag={"arrival_touched": True, "portainer_instance_id": str(uuid7())},
            recreate_route="portainer",
            portainer_stack_id_created=77,
        )
        n.b.answers["stack.start"] = lambda op: pb.OperationResult(
            outcome=pb.OPERATION_OUTCOME_FAILED,
            stack_start=pb.StackStartResult(failure=pb.STACK_FAILURE_NOT_HEALTHY),
        )
        go_on(env, mid)
        pump(n.agents, lambda: ended(env, mid), 40)
        assert portainer.deleted == []
        assert env.get(mid)["state"] == "rollback_failed"
        assert not n.a.of_type("stack.start")


def test_a_deploy_of_another_portainer_is_waited_for_by_time(
    env: Env, portainer: CreatingPortainer
) -> None:
    """F22: "start on the old node" cannot ask the Portainer that got the create, and what the
    one of now says of that number means nothing: refused while the deploy may still go on,
    possible once it cannot (the new node itself shows no container)."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        portainer.fake.stacks = [stack_record(77, "unrelated", 2)]
        mid = seed(
            env,
            n,
            state="rollback_failed",
            recreate_route="portainer",
            portainer_stack_id_created=77,
            portainer_create_sent_at=utcnow(),
            result={"portainer_instance_id": str(uuid7())},
        )

        def start() -> Any:
            env.c.advance(seconds=31)
            return post_pumping(env, n.agents, f"{URL}/{mid}/start-origin", {"name": "example"})

        r = start()
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "portainer_deploying"
        assert not n.a.of_type("stack.start")
        portainer.fake.stacks[0]["Status"] = 3
        change(env, mid, portainer_create_sent_at=utcnow() - timedelta(days=1))
        r = start()
        assert r.status_code == 202, r.text


# --- the administrator's actions (F26, F28) ---------------------------------------------------


def test_every_action_is_written_down_with_name_and_address(env: Env) -> None:
    """F26: once each, with who asked for it and from where; the switch names the warnings."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = first(env, n)
        assert precopy(env, n, mid) == "precopied"
        accept_all(env, mid)
        accepted = env.get(mid)["choices"]["accepted"]
        assert accepted
        assert env.client.post(f"{URL}/{mid}/check").status_code == 202
        pump(n.agents, lambda: env.state(mid) == "precopied", 30)
        accept_all(env, mid)
        r = env.client.post(f"{URL}/{mid}/switch", json={"name": "example"}, headers=env.up())
        assert r.status_code == 202, r.text
        assert env.client.post(f"{URL}/{mid}/cancel").status_code == 200
        pump(n.agents, lambda: ended(env, mid), 40)
        assert env.client.post(f"{URL}/{mid}/cancel").status_code == 200
        again(env, n, mid)
        asked = [
            e
            for e in env.rows(select(AuditEntry).order_by(AuditEntry.id))
            if e.action.startswith("migration.") and e.actor != "system"
        ]
        assert [e.action for e in asked if e.action != "migration.choices"] == [
            "migration.plan",
            "migration.precopy",
            "migration.check",
            "migration.switch",
            "migration.cancel",
            "migration.cancel",
            "migration.plan",
        ]
        assert "migration.choices" in {e.action for e in asked}
        assert {e.actor_name for e in asked} == {ADMIN_NAME} and all(e.ip for e in asked)
        [switch] = [e for e in asked if e.action == "migration.switch"]
        assert switch.detail["accepted"] == accepted


def test_the_cleanup_tried_again_is_written_down(env: Env) -> None:
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n, state="cleaning", result={"cleanup_failed": True})
        assert env.client.post(f"{URL}/{mid}/retry-cleanup").status_code == 202
        [entry] = env.rows(select(AuditEntry).where(AuditEntry.action == "migration.retry_cleanup"))
        assert entry.actor_name == ADMIN_NAME and entry.ip


def test_two_starts_on_the_old_node_are_one(env: Env, monkeypatch: Any) -> None:
    """F28: the second request is accepted while the first still waits for the new node."""
    with ExitStack() as stack:
        n = Nodes(env, stack)
        mid = seed(env, n, state="rollback_failed")
        service = runtime_of(env.client).migrations
        assert service is not None
        spent: list[str] = []

        def by(who: str) -> Any:
            async def confirm(*_: Any, **__: Any) -> None:
                spent.append(who)

            return confirm

        waits = [True]

        async def arrival_down(*_: Any) -> None:
            if waits:
                waits.clear()
                await service.start_origin(UUID(mid), "second", confirm=by("second"))

        monkeypatch.setattr(service, "_arrival_down", arrival_down)

        async def first_request() -> str:
            try:
                await service.start_origin(UUID(mid), "first", confirm=by("first"))
            except MigrationRefusedError as err:
                return str(err.code)
            return "accepted"

        assert call(env.client, first_request) == "wrong_state"
        assert spent == ["second"], "the refused request spent nothing"
