"""Schedules of a whole node and with a destination of their own: what is refused, what joins by
itself, what waits for a yes."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import Component, Node, Stack
from ferryway_central.db.models_alerts import Alert
from ferryway_central.db.models_destinations import Destination
from ferryway_central.db.models_schedules import (
    Schedule,
    ScheduleExclusion,
    ScheduleItem,
    ScheduleScope,
)
from ferryway_central.inventory import apply
from ferryway_central.inventory.assembly import Assembler
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.schedule import members
from tests import inventory_fixtures as fx
from tests.test_schedules_api import Env, c, env  # noqa: F401

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("container", "why"),
    [
        ({"image_ref": "registry.example.test/portainer/portainer-ce:2.45"}, "portainer"),
        ({"image_ref": "portainer/agent@sha256:00"}, "portainer"),
        ({"image_ref": "jc21/nginx-proxy-manager:latest"}, "proxy"),
        ({"image_ref": "nginx:1", "ports": [{"host_port": 443, "protocol": "tcp"}]}, "proxy"),
        ({"image_ref": "nginx:1", "ports": [{"host_port": 8081, "protocol": "tcp"}]}, None),
        (
            {"image_ref": "app", "ports": [{"host_port": 80, "host_ip": "127.0.0.1"}]},
            None,
        ),
    ],
)
def test_critical(container: dict[str, Any], why: str | None) -> None:
    assert members.critical([container]) == why


def add(env: Env, *rows: Any) -> None:  # noqa: F811
    async def _add() -> None:
        async with env.client.app.state.runtime.session_factory() as db:  # type: ignore[attr-defined]
            for row in rows:
                db.add(row)
                await db.flush()
            await db.commit()

    assert env.client.portal is not None
    env.client.portal.call(_add)


def destination(name: str = "nas-example") -> Destination:
    return Destination(
        name=name, kind="local", root="ferryway", params={"path": "/srv/x"}, secrets=b""
    )


def test_whole_node(env: Env) -> None:  # noqa: F811
    app, db_, proxy = (UUID(s) for s in env.add_stacks("app", "db", "proxy"))
    env.add_stacks("elsewhere", node="node-other")
    summary = {"image_ref": "traefik:3", "ports": []}
    add(env, Component(stack_id=proxy, kind="container", key="t", summary=summary, present=True))
    dest = destination()
    add(env, dest)
    node = env.rows(select(Node).where(Node.name == "node-example"))[0]

    listed = env.call("GET", "/schedules/candidates").json()
    assert [(s["stack_name"], s["critical"]) for s in listed] == [
        ("app", None),
        ("db", None),
        ("proxy", "proxy"),
        ("elsewhere", None),
    ]

    r = env.create([], node_id=str(node.id))
    assert (r.status_code, r.json()["code"]) == (422, "destination_required")
    whole = {"node_id": str(node.id), "destination_id": str(dest.id)}
    r = env.create([], **whole)
    assert (r.status_code, r.json()["code"]) == (422, "confirm_stacks")
    r = env.create([str(db_)], **whole, excluded_stack_ids=[str(proxy)])
    assert r.status_code == 201, r.text
    out = r.json()
    assert [i["stack_name"] for i in out["items"]] == ["db", "app"]  # the order given, then names
    assert out["excluded"] == [
        {"stack_id": str(proxy), "stack_name": "proxy", "reason": "chosen"},
    ]
    assert (out["node_name"], out["destination_name"]) == ("node-example", "nas-example")
    # Every copy has a destination, so nothing is reported.
    assert "no_destination" not in {w["code"] for w in out["warnings"]}

    r = env.call(
        "PUT",
        f"/schedules/{out['id']}/items",
        json={"stack_ids": [str(app)], **whole, "confirmed_stack_ids": [str(proxy)]},
    )
    assert r.status_code == 200, r.text
    assert [i["stack_name"] for i in r.json()["items"]] == ["app", "db", "proxy"]
    assert r.json()["excluded"] == []
    # Already in: it is not asked again.
    r = env.call("PUT", f"/schedules/{out['id']}/items", json={"stack_ids": [str(app)], **whole})
    assert r.status_code == 200, r.text

    # Back to a list: each stack on its own destination again.
    r = env.call("PUT", f"/schedules/{out['id']}/items", json={"stack_ids": [str(app)]})
    assert (r.json()["node_id"], r.json()["destination_id"]) == (None, None)
    assert {w["code"] for w in r.json()["warnings"]} >= {"no_destination"}


def test_refusals(env: Env) -> None:  # noqa: F811
    (app,) = env.add_stacks("app")
    off = destination("off")
    off.enabled = False
    add(env, off)
    unknown = "01a00000-0000-7000-8000-000000000000"
    for scope, code in (
        ({"destination_id": unknown}, "unknown_destination"),
        ({"destination_id": str(off.id)}, "destination_disabled"),
        ({"node_id": unknown, "destination_id": unknown}, "unknown_destination"),
    ):
        r = env.create([app], **scope)
        assert (r.status_code, r.json()["code"]) == (422, code)


async def test_a_new_stack_joins_and_a_proxy_waits(session: AsyncSession) -> None:
    node = Node(name="node-example", status="active", connected=True)
    dest = destination()
    schedule = Schedule(
        name="nightly",
        at_time="02:30",
        weekdays=[0],
        time_zone="UTC",
        active_since=NOW,
        created_by="x",
    )
    for row in (node, dest, schedule):
        session.add(row)
        await session.flush()
    session.add(ScheduleScope(schedule_id=schedule.id, node_id=node.id, destination_id=dest.id))
    await session.commit()
    proxy = fx.single_stack(fx.container("proxy", "a" * 64, image="traefik:3"))
    plain = fx.single_stack(fx.container("app", "b" * 64))

    async def seen(inventory_id: str, *stacks: pb.InvStack) -> None:
        inv = Assembler().add(node.id, fx.inventory(list(stacks), inventory_id=inventory_id), NOW)
        assert inv is not None
        await apply.apply(session, inv, NOW)
        await session.commit()

    await seen("inv-1", plain, proxy)
    await seen("inv-2", plain, proxy)  # known now: nothing is added twice
    names = {s.id: s.name for s in await session.scalars(select(Stack))}
    items = list(await session.scalars(select(ScheduleItem)))
    assert [names[i.stack_id] for i in items] == ["app"]
    (left_out,) = await session.scalars(select(ScheduleExclusion))
    assert (names[left_out.stack_id], left_out.reason) == ("proxy", "confirm")
    events = {a.event: a.params for a in await session.scalars(select(Alert))}
    assert events["stack_scheduled"]["stack"] == "app"
    assert (events["stack_needs_choice"]["stack"], events["stack_needs_choice"]["reason"]) == (
        "proxy",
        "proxy",
    )
