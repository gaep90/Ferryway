"""Stacks API with a fake agent: inventory over the channel, definition reads, versions,
masked view and diff, reveal and download (step-up, audit), roles, component and database
choices, standalone containers as backup units, fast-read edge cases."""

import asyncio
import io
import logging
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ferryway_central.channel import protocol
from ferryway_central.config import Settings
from ferryway_central.db.models import AuditEntry, DefinitionVersion, Operation
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import inventory_fixtures as fx
from tests import secrets_fixtures as sx
from tests.agents import (
    agent_client,
    channel,
    connect,
    expect_refused,
    send,
    wait_until,
)
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    enrol_user,
    install_clock,
    login,
    other_client,
    running,
    session_of,
    step_up,
)
from tests.stage4 import (
    accept,
    answer_reads,
    compose_result,
    connected_node,
    container_result,
    expect_operation,
    finish,
    no_frame,
    wait_operation,
)

OBSERVER = "observer-example"
OBSERVER_PASSWORD = "test-only-observer-pw1"  # noqa: S105 - fake test value


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock
) -> Iterator[tuple[TestClient, TestClient, Admin]]:
    caplog.set_level(logging.INFO)
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        with agent_client(client) as agent:
            yield client, agent, admin


def rows(client: TestClient, statement: Any) -> list[Any]:
    with session_of(client) as db:
        return db(statement)


def stacks_by_key(client: TestClient) -> dict[str, dict[str, Any]]:
    r = client.get("/api/v1/stacks")
    assert r.status_code == 200, r.text
    return {s["key"]: s for s in r.json()}


def inventory_and_reads(client: TestClient, ws: Any) -> dict[str, dict[str, Any]]:
    send(ws, pb.Frame(inventory=fx.default_inventory()))
    answer_reads(
        ws, {"compose:example": compose_result(), "container:tool-example": container_result()}
    )
    wait_until(lambda: all(s["definition_read_at"] for s in stacks_by_key(client).values()))
    return stacks_by_key(client)


def make_observer(client: TestClient, c: Clock, admin: Admin) -> None:
    r = client.post(
        "/api/v1/users",
        json={"username": OBSERVER, "password": OBSERVER_PASSWORD, "role": "observer"},
        headers=step_up(c, admin.secret),
    )
    assert r.status_code == 201, r.text


def test_inventory_and_definitions_end_to_end(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (node, ws):
        stacks = inventory_and_reads(client, ws)
        compose, single = stacks["compose:example"], stacks["container:tool-example"]
        assert compose["kind"] == "compose" and single["kind"] == "container"
        assert compose["node_name"] == "node-example"
        assert compose["definition_source"] == "compose_files"
        assert compose["definition_drift"] == "none"
        assert single["definition_source"] == "docker"
        assert single["definition_drift"] == "not_applicable"
        assert compose["has_database"] is True and single["has_database"] is False
        assert compose["containers_total"] == 2 and compose["containers_running"] == 2

        # The node page.
        r = client.get(f"/api/v1/nodes/{node.node_id}")
        body = r.json()
        assert body["inventory_stale"] is False
        assert body["unattached_volumes"] == ["orphan_cache"]
        assert body["excluded_ferryway_containers"] == 1

        # Versions, masked view, diff.
        r = client.get(f"/api/v1/stacks/{compose['id']}/definitions")
        assert [v["version"] for v in r.json()] == [1]
        r = client.get(f"/api/v1/stacks/{compose['id']}/definitions/1")
        assert r.status_code == 200
        view = r.text
        for secret in (
            sx.DOTENV_SECRET,
            sx.ENV_FILE_SECRET,
            sx.INLINE_SECRET,
            sx.FLAG_SECRET,
            sx.CIFS_SECRET,
            sx.URL_SECRET,
            sx.LABEL_SECRET,
        ):
            assert secret not in view, secret
        names = [p["name"] for p in r.json()["parts"]]
        assert names == [
            "/srv/example/app/compose.yaml",
            "/srv/example/app/.env",
            "/srv/example/app/app.env",
            "docker",
        ]

        # Same content again (only a touch, a new mtime): no new version.
        r = client.post(f"/api/v1/stacks/{compose['id']}/definition/read")
        assert r.status_code == 202, r.text
        op_id = r.json()["operation_id"]
        result = compose_result()
        result.definition.files[1].mtime_unix_ms = 999
        answer_reads(ws, {"compose:example": result})
        assert wait_operation(client, op_id)["detail"] is None
        assert len(client.get(f"/api/v1/stacks/{compose['id']}/definitions").json()) == 1

        # .env changed: drift newer, new version, masked diff.
        r = client.post(f"/api/v1/stacks/{compose['id']}/definition/read")
        op_id = r.json()["operation_id"]
        changed = sx.DOTENV.replace(sx.DOTENV_SECRET, "test-only-new-value-1N")
        answer_reads(
            ws, {"compose:example": compose_result(dotenv=changed, drift=pb.DEFINITION_DRIFT_NEWER)}
        )
        assert wait_operation(client, op_id)["detail"] == "version 2"
        stack = client.get(f"/api/v1/stacks/{compose['id']}").json()
        assert stack["definition_drift"] == "newer"
        assert stack["definition_source"] == "docker"  # files differ from what runs
        r = client.get(f"/api/v1/stacks/{compose['id']}/definitions/2/diff", params={"against": 1})
        assert r.status_code == 200
        diff = {p["name"]: p["diff"] for p in r.json()["parts"]}
        assert "DB_PASSWORD=«hidden:" in diff["/srv/example/app/.env"]
        assert diff["/srv/example/app/compose.yaml"] == ""
        assert sx.DOTENV_SECRET not in r.text and "test-only-new-value-1N" not in r.text

        # Reveal needs step-up and is audited with stack and version only.
        url = f"/api/v1/stacks/{compose['id']}/definitions/1/reveal"
        r = client.post(url)
        assert r.status_code == 403 and r.headers.get("X-Ferryway-Step-Up") == "required"
        r = client.post(url, headers=step_up(c, admin.secret))
        assert r.status_code == 200
        assert sx.DOTENV_SECRET in r.text and r.json()["masked"] is False
        r = client.post(
            f"/api/v1/stacks/{compose['id']}/definitions/1/download",
            headers=step_up(c, admin.secret),
        )
        assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            assert sx.DOTENV_SECRET.encode() in zf.read("compose/srv/example/app/.env")
        entries = rows(
            client,
            select(AuditEntry).where(
                AuditEntry.action.in_(["definition.reveal", "definition.download"])
            ),
        )
        assert {(e.action, e.target) for e in entries} == {
            ("definition.reveal", f"stack:{compose['id']}"),
            ("definition.download", f"stack:{compose['id']}"),
        }
        assert all(e.detail == {"version": 1} for e in entries)

        # Stored encrypted.
        versions = rows(client, select(DefinitionVersion))
        assert all(sx.DOTENV_SECRET.encode() not in v.content for v in versions)


def test_observer_sees_stacks_but_never_definitions(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (_node, ws):
        stacks = inventory_and_reads(client, ws)
    stack_id = stacks["compose:example"]["id"]
    comp_id = client.get(f"/api/v1/stacks/{stack_id}").json()["components"][0]["id"]
    make_observer(client, c, admin)
    with other_client(client, headers=dict(CSRF)) as obs:
        secret, _ = enrol_user(obs, c, OBSERVER, OBSERVER_PASSWORD)
        r = obs.get("/api/v1/stacks")
        assert r.status_code == 200 and len(r.json()) == 2
        detail = obs.get(f"/api/v1/stacks/{stack_id}")
        assert detail.status_code == 200
        assert detail.json()["definition_drift"] == "none"  # flags yes, versions never
        assert "definitions" not in detail.json()
        for method, path in (
            ("GET", f"/api/v1/stacks/{stack_id}/definitions"),
            ("GET", f"/api/v1/stacks/{stack_id}/definitions/1"),
            ("GET", f"/api/v1/stacks/{stack_id}/definitions/1/diff?against=1"),
            ("POST", f"/api/v1/stacks/{stack_id}/definitions/1/reveal"),
            ("POST", f"/api/v1/stacks/{stack_id}/definitions/1/download"),
            ("POST", f"/api/v1/stacks/{stack_id}/definition/read"),
            ("PATCH", f"/api/v1/stacks/{stack_id}"),
            ("PATCH", f"/api/v1/stacks/{stack_id}/components/{comp_id}"),
            ("DELETE", f"/api/v1/stacks/{stack_id}"),
            ("POST", f"/api/v1/nodes/{stacks['compose:example']['node_id']}/inventory"),
            ("POST", "/api/v1/portainer-instances"),
            ("POST", "/api/v1/portainer-instances/certificate"),
        ):
            r = obs.request(method, path, json={}, headers=step_up(c, secret))
            assert r.status_code == 403, (method, path, r.status_code)
            assert sx.DOTENV_SECRET not in r.text


def test_component_and_database_choices(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (_node, ws):
        stacks = inventory_and_reads(client, ws)
        for key in ("compose:example", "container:tool-example"):
            stack = client.get(f"/api/v1/stacks/{stacks[key]['id']}").json()
            comps = {(x["kind"], x["key"]): x for x in stack["components"]}
            base = f"/api/v1/stacks/{stack['id']}/components"
            for (kind, ckey), comp in comps.items():
                r = client.patch(f"{base}/{comp['id']}", json={"included": False})
                if comp["locked_reason"]:
                    assert r.status_code == 409 and r.json()["code"] == "component_locked", ckey
                elif kind in ("container", "network"):
                    assert r.status_code == 409 and r.json()["code"] == "component_not_choosable"
                else:
                    assert r.status_code == 200, (kind, ckey, r.text)
                    assert r.json()["included"] is False
            # Standalone container: its volume and image have the same choice (owner decision).
            if key == "container:tool-example":
                assert comps[("volume", "tool-data")]["choosable"] is True
                assert comps[("image", "busybox:1.37")]["choosable"] is True
        sid = stacks["container:tool-example"]["id"]
        r = client.patch(f"/api/v1/stacks/{sid}", json={"has_database": True})
        assert r.status_code == 200 and r.json()["has_database"] is True
        # Rediscovery keeps both choices.
        send(ws, pb.Frame(inventory=fx.default_inventory(inventory_id="inv-2")))
        no_frame(ws)
        stack = client.get(f"/api/v1/stacks/{sid}").json()
        assert stack["has_database"] is True and stack["has_database_detected"] is False
        assert all(
            not x["included"] for x in stack["components"] if x["kind"] in ("volume", "image")
        )
        r = client.patch(f"/api/v1/stacks/{sid}", json={"has_database": None})
        assert r.json()["has_database"] is False
    actions = {e.action for e in rows(client, select(AuditEntry))}
    assert {"stack.update", "stack.component.update"} <= actions


def test_missing_stack_delete(env: tuple[TestClient, TestClient, Admin], c: Clock) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (_node, ws):
        stacks = inventory_and_reads(client, ws)
        sid = stacks["container:tool-example"]["id"]
        r = client.request("DELETE", f"/api/v1/stacks/{sid}", json={"name": "tool-example"})
        assert r.status_code == 409 and r.json()["code"] == "stack_not_missing"
        only_compose = fx.default_inventory(inventory_id="inv-2")
        del only_compose.stacks[1]
        send(ws, pb.Frame(inventory=only_compose))
        wait_until(lambda: stacks_by_key(client)["container:tool-example"]["status"] == "missing")
        r = client.request("DELETE", f"/api/v1/stacks/{sid}", json={"name": "wrong"})
        assert r.status_code == 422
        r = client.request("DELETE", f"/api/v1/stacks/{sid}", json={"name": "tool-example"})
        assert r.status_code == 200
        assert "container:tool-example" not in stacks_by_key(client)


def test_requested_inventory_and_operation_states(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (node, ws):
        r = client.post(f"/api/v1/nodes/{node.node_id}/inventory")
        assert r.status_code == 202, r.text
        op_id = r.json()["operation_id"]
        op = expect_operation(ws)
        assert op.type == "inventory" and op.operation_id == op_id
        assert op.WhichOneof("typed_params") == "inventory"
        # BUSY: the central sends the same operation again after 5 seconds.
        send(
            ws,
            pb.Frame(
                operation_rejected=pb.OperationRejected(
                    operation_id=op_id, reason=pb.REJECT_REASON_BUSY
                )
            ),
        )
        again = expect_operation(ws, timeout=8.0)
        assert again.operation_id == op_id
        accept(ws, again)
        wait_operation(client, op_id, "running")
        send(
            ws, pb.Frame(inventory=fx.default_inventory(operation_id=op_id, inventory_id="inv-req"))
        )
        finish(
            ws,
            again,
            pb.OperationResult(
                outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                inventory=pb.InventoryResult(inventory_id="inv-req", chunk_count=1),
            ),
        )
        wait_operation(client, op_id)
        answer_reads(
            ws, {"compose:example": compose_result(), "container:tool-example": container_result()}
        )


def test_outdated_agent_and_forged_answers(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (node, ws):
        stacks = inventory_and_reads(client, ws)
        sid = stacks["compose:example"]["id"]
        # A stage 3 agent answers UNKNOWN_TYPE.
        op_id = client.post(f"/api/v1/stacks/{sid}/definition/read").json()["operation_id"]
        op = expect_operation(ws)
        send(
            ws,
            pb.Frame(
                operation_rejected=pb.OperationRejected(
                    operation_id=op_id, reason=pb.REJECT_REASON_UNKNOWN_TYPE
                )
            ),
        )
        assert wait_operation(client, op_id, "failed")["detail"] == "agent_outdated"
        # An answer for another stack key than the operation asked about.
        op_id = client.post(f"/api/v1/stacks/{sid}/definition/read").json()["operation_id"]
        op = expect_operation(ws)
        accept(ws, op)
        finish(ws, op, container_result("container:tool-example", env_secret="test-only-forged-1F"))  # noqa: S106
        assert wait_operation(client, op_id, "failed")["detail"] == "stack_mismatch"
        # Results for unknown operations are ignored.
        send(
            ws,
            pb.Frame(
                operation_result=pb.OperationResult(
                    operation_id="00000000-0000-7000-8000-000000000000",
                    outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
                )
            ),
        )
        assert len(client.get(f"/api/v1/stacks/{sid}/definitions").json()) == 1
        # Two requests at the same moment (an inventory and a user): one operation.
        ops = client.app.state.runtime.ops  # type: ignore[attr-defined]

        async def both() -> list[tuple[Any, bool]]:
            return list(
                await asyncio.gather(
                    ops.request_definition_read(UUID(sid), "system"),
                    ops.request_definition_read(UUID(sid), "system"),
                )
            )

        first, second = client.portal.call(both)
        assert first[0] == second[0] and sorted((first[1], second[1])) == [False, True]
        expect_operation(ws)
    # Disconnected: open operations end as unknown; new requests are refused.
    r = client.post(f"/api/v1/stacks/{sid}/definition/read")
    assert r.status_code == 409 and r.json()["code"] == "node_not_connected"
    r = client.post(f"/api/v1/nodes/{node.node_id}/inventory")
    assert r.status_code == 409


def test_reconnect_ends_operations_of_the_replaced_connection(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (node, old):
        stacks = inventory_and_reads(client, old)
        sid = stacks["compose:example"]["id"]
        op_id = client.post(f"/api/v1/stacks/{sid}/definition/read").json()["operation_id"]
        accept(old, expect_operation(old))
        c.advance(seconds=1)
        # The agent reconnects: the read sent on the old connection is lost with it.
        with channel(agent, node.fingerprint) as new:
            connect(new)
            expect_refused(old, pb.REFUSED_REASON_SUPERSEDED, protocol.CLOSE_SUPERSEDED)
            assert wait_operation(client, op_id, "unknown")["detail"] == "node_disconnected"
            c.advance(seconds=1)
            # A new read is sent at once on the new connection, not merged into the lost one.
            r = client.post(f"/api/v1/stacks/{sid}/definition/read")
            assert r.status_code in (200, 202) and r.json()["operation_id"] != op_id
            op = expect_operation(new)
            assert op.operation_id == r.json()["operation_id"]


def test_moved_definition_and_failed_helper_keep_files(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (_node, ws):
        stacks = inventory_and_reads(client, ws)
        sid = stacks["compose:example"]["id"]
        # Helper failed (no files, none missing): files part kept, drift unknown.
        op_id = client.post(f"/api/v1/stacks/{sid}/definition/read").json()["operation_id"]
        answer_reads(
            ws, {"compose:example": compose_result(files=False, drift=pb.DEFINITION_DRIFT_UNKNOWN)}
        )
        wait_operation(client, op_id)
        assert len(client.get(f"/api/v1/stacks/{sid}/definitions").json()) == 1
        assert client.get(f"/api/v1/stacks/{sid}").json()["definition_drift"] == "unknown"
        # Moved: a version without the files.
        op_id = client.post(f"/api/v1/stacks/{sid}/definition/read").json()["operation_id"]
        answer_reads(
            ws,
            {
                "compose:example": compose_result(
                    files=False, missing=True, drift=pb.DEFINITION_DRIFT_MOVED
                )
            },
        )
        wait_operation(client, op_id)
        stack = client.get(f"/api/v1/stacks/{sid}").json()
        assert stack["definition_drift"] == "moved" and stack["definition_source"] == "docker"
        versions = client.get(f"/api/v1/stacks/{sid}/definitions").json()
        assert versions[0]["version"] == 2
        parts = [
            p["name"] for p in client.get(f"/api/v1/stacks/{sid}/definitions/2").json()["parts"]
        ]
        assert parts == ["docker"]


def test_operation_rows_never_hold_content(
    env: tuple[TestClient, TestClient, Admin], c: Clock
) -> None:
    client, agent, admin = env
    with connected_node(client, agent, c, admin) as (_node, ws):
        inventory_and_reads(client, ws)
    for op in rows(client, select(Operation)):
        assert set(op.params or {}) <= {"stack_key", "read_compose_files", "signature"}
