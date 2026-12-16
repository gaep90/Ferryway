"""Helpers for stage 4 API tests: a connected fake agent that sends inventories and answers
fast reads. All values are invented."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession

from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from tests import secrets_fixtures as sx
from tests.agents import EnrolledNode, add_node, channel, connect, expect_frame, recv, send
from tests.helpers import Admin, Clock, settle

WORKDIR = "/srv/example/app"


@contextmanager
def connected_node(
    client: TestClient, agent: TestClient, c: Clock, admin: Admin, name: str = "node-example"
) -> Iterator[tuple[EnrolledNode, WebSocketTestSession]]:
    node = add_node(client, agent, c, admin, name)
    with channel(agent, node.fingerprint) as ws:
        connect(ws)
        settle(client)  # the matching the connection triggered
        yield node, ws


def expect_operation(ws: WebSocketTestSession, timeout: float = 5.0) -> pb.Operation:
    frame = recv(ws, timeout)
    assert isinstance(frame, pb.Frame) and frame.WhichOneof("body") == "operation", frame
    return frame.operation


def accept(ws: WebSocketTestSession, op: pb.Operation) -> None:
    send(ws, pb.Frame(operation_accepted=pb.OperationAccepted(operation_id=op.operation_id)))


def finish(ws: WebSocketTestSession, op: pb.Operation, result: pb.OperationResult) -> None:
    result.operation_id = op.operation_id
    send(ws, pb.Frame(operation_result=result))


def docker_description(name: str, *, env_secret: str = sx.INLINE_SECRET) -> bytes:
    desc = {
        "containers": [
            {
                "Name": name,
                "Config": {
                    "Env": [f"APP_SECRET={env_secret}"],
                    "Image": "busybox:1.37",
                    "Cmd": ["serve", "--password", sx.EXEC_FLAG_SECRET],
                    "Healthcheck": {
                        "Test": ["CMD", "probe", "--auth-token", sx.HEALTHCHECK_SECRET]
                    },
                    "Labels": {
                        "org.opencontainers.image.source": (
                            f"https://{sx.URL_TOKEN_SECRET}@git.example.test/team/web.git"
                        )
                    },
                },
                "HostConfig": {
                    "RestartPolicy": {"Name": "unless-stopped"},
                    "Mounts": [sx.VOLUME_MOUNT],
                },
            }
        ],
        "networks": [],
        "volumes": [
            {
                "Name": "share",
                "Driver": "local",
                "Options": {"type": "cifs", "o": f"password={sx.CIFS_SECRET}"},
            }
        ],
    }
    return json.dumps(desc, sort_keys=True).encode()


def compose_result(
    key: str = "compose:example",
    *,
    dotenv: str = sx.DOTENV,
    drift: int = pb.DEFINITION_DRIFT_NONE,
    files: bool = True,
    missing: bool = False,
) -> pb.OperationResult:
    result = pb.DefinitionResult(
        stack_key=key,
        working_dir=WORKDIR,
        config_files=[f"{WORKDIR}/compose.yaml"],
        drift=drift,
        compose_version="5.8.0",
        docker_description=docker_description("example-app-1"),
        service_hashes=[
            pb.ServiceHash(
                service="app", label_hash="h", current_hash="h", deployed_compose_version="5.8.0"
            )
        ],
    )
    if files:
        result.files.extend(
            [
                pb.DefinitionFile(
                    path=f"{WORKDIR}/compose.yaml",
                    role=pb.FILE_ROLE_COMPOSE,
                    content=sx.COMPOSE.encode(),
                ),
                pb.DefinitionFile(
                    path=f"{WORKDIR}/.env",
                    role=pb.FILE_ROLE_DOTENV,
                    content=dotenv.encode(),
                    mtime_unix_ms=1,
                ),
                pb.DefinitionFile(
                    path=f"{WORKDIR}/app.env",
                    role=pb.FILE_ROLE_SERVICE_ENV_FILE,
                    content=sx.APP_ENV.encode(),
                ),
            ]
        )
    if missing:
        result.missing_files.append(f"{WORKDIR}/compose.yaml")
    return pb.OperationResult(outcome=pb.OPERATION_OUTCOME_SUCCEEDED, definition=result)


def container_result(
    key: str = "container:tool-example", *, env_secret: str = sx.INLINE_SECRET
) -> pb.OperationResult:
    return pb.OperationResult(
        outcome=pb.OPERATION_OUTCOME_SUCCEEDED,
        definition=pb.DefinitionResult(
            stack_key=key,
            drift=pb.DEFINITION_DRIFT_NOT_APPLICABLE,
            docker_description=docker_description(key.split(":", 1)[1], env_secret=env_secret),
        ),
    )


def answer_reads(
    ws: WebSocketTestSession, results: dict[str, pb.OperationResult]
) -> dict[str, pb.Operation]:
    """Answer one ``definition.read`` per key of ``results`` (any order)."""
    seen: dict[str, pb.Operation] = {}
    while len(seen) < len(results):
        # Reads follow the first inventory in tasks of their own: slow on a loaded machine.
        op = expect_operation(ws, timeout=30.0)
        assert op.type == "definition.read", op
        key = op.read_definition.stack_key
        assert key in results and key not in seen, key
        seen[key] = op
        accept(ws, op)
        finish(ws, op, results[key])
    return seen


def wait_operation(client: TestClient, op_id: str, status: str = "succeeded") -> dict[str, Any]:
    from tests.agents import wait_until

    body: dict[str, Any] = {}

    def done() -> bool:
        nonlocal body
        r = client.get(f"/api/v1/operations/{op_id}")
        assert r.status_code == 200, r.text
        body = r.json()
        return bool(body["status"] == status)

    try:
        wait_until(done)
    except AssertionError:
        # Say where it stopped: a slow machine leaves it open, a bug usually fails it.
        raise AssertionError(
            f"operation not {status} in time: status {body.get('status')!r},"
            f" detail {body.get('detail')!r}"
        ) from None
    return body


def no_frame(ws: WebSocketTestSession, timeout: float = 0.3) -> None:
    try:
        frame = recv(ws, timeout)
    except TimeoutError:
        return
    raise AssertionError(f"unexpected frame {frame}")


__all__ = ["expect_frame"]
