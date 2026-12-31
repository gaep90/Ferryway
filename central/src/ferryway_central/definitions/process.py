"""Processing of a ``DefinitionResult`` (answer of a ``definition.read`` operation).

1. The answer must belong to an open ``definition.read`` operation of the sending node, for the
   stack key that operation asked about (a node can never write another stack's definition).
2. Parts: the Portainer part is fetched from Portainer when the stack is matched to a
   Portainer stack (unreachable: the last Portainer part is kept and the stack gets the
   ``portainer_unreachable`` flag); the Compose files part comes from the answer (a failed
   helper keeps the last files part; files that are really missing give a part without them);
   the Docker description always comes from the answer (kept from the last version when
   missing).
3. Source: Portainer-matched and reachable -> ``portainer``; else files read and drift ``none``
   -> ``compose_files``; else ``docker``.
4. One transaction: a new version when the bundle's HMAC changed, the stack's source, drift,
   flags and signature, the operation's outcome.

Limits: each file at most :data:`MAX_FILE`, all files :data:`MAX_FILES_TOTAL`, the Docker
description :data:`MAX_DOCKER`; over a limit the operation fails with
``definition_too_large``.
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ferryway_central.channel.protocol import clean_text
from ferryway_central.db.engine import read_session
from ferryway_central.db.models import (
    DefinitionDrift,
    DefinitionSource,
    Node,
    Operation,
    OperationStatus,
    Stack,
    StackKind,
)
from ferryway_central.definitions import bundle as bundles
from ferryway_central.definitions import drift as drift_table
from ferryway_central.inventory.plain import enum_name
from ferryway_central.operations import store
from ferryway_central.portainer.client import PortainerError
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.runtime import Runtime
from ferryway_central.security.crypto import DecryptionError

log = logging.getLogger(__name__)

MAX_FILE = 1024 * 1024
MAX_FILES_TOTAL = 2 * 1024 * 1024
MAX_DOCKER = 1024 * 1024
MAX_WARNINGS = 20
EDGE_PATH = re.compile(r"/edge_stacks/(\d+)(?:/|$)")
"""Folder of an Edge Stack inside the container of Portainer's Edge Agent: no file on the node."""
PORTAINER_PATH = re.compile(r"^/data/compose/\d+$")


class DefinitionError(Exception):
    """The answer is refused; ``code`` goes into the operation detail."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class _Snapshot:
    op_params: dict[str, Any]
    stack_id: UUID
    stack_kind: str
    portainer_instance_id: UUID | None
    portainer_stack_id: int | None
    node_instance_id: UUID | None
    """Portainer instance the node belongs to, whatever made the stack."""
    previous: dict[str, Any] | None


def _warnings(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        code = clean_text(item, 128)
        if code and code not in out:
            out.append(code)
    return out[:MAX_WARNINGS]


def compose_part(result: pb.DefinitionResult) -> dict[str, Any]:
    files = []
    total = 0
    for f in result.files:
        if len(f.content) > MAX_FILE:
            raise DefinitionError("definition_too_large")
        total += len(f.content)
        files.append(
            bundles.file_entry(
                clean_text(f.path, 4096), enum_name(pb.FileRole.DESCRIPTOR, f.role), f.content
            )
        )
    if total > MAX_FILES_TOTAL:
        raise DefinitionError("definition_too_large")
    return {
        "working_dir": clean_text(result.working_dir, 4096),
        "config_files": [clean_text(p, 4096) for p in result.config_files],
        "environment_file": clean_text(result.environment_file, 4096),
        "environment_files": [clean_text(p, 4096) for p in result.environment_files],
        "missing_files": sorted(clean_text(p, 4096) for p in result.missing_files),
        "files": files,
    }


def docker_part(result: pb.DefinitionResult) -> Any:
    if not result.docker_description:
        return None
    if len(result.docker_description) > MAX_DOCKER:
        raise DefinitionError("definition_too_large")
    try:
        value = json.loads(result.docker_description.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DefinitionError("docker_description_invalid") from None
    # PostgreSQL never sees it (encrypted), but keep the bundle canonical and NUL-free anyway.
    return _strip_nul(value)


def _strip_nul(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_strip_nul(v) for v in value]
    if isinstance(value, dict):
        return {str(k).replace("\x00", ""): _strip_nul(v) for k, v in value.items()}
    return value


async def _snapshot(runtime: Runtime, op_id: UUID, node_id: UUID, stack_key: str) -> _Snapshot:
    keys = runtime.keys
    assert keys is not None
    async with read_session(runtime.session_factory) as db:
        op = await db.get(Operation, op_id)
        if (
            op is None
            or op.node_id != node_id
            or op.type != store.TYPE_DEFINITION_READ
            or op.status not in {s.value for s in OperationStatus.open()}
        ):
            raise DefinitionError("unknown_operation")
        params = dict(op.params or {})
        if op.stack_id is None or params.get("stack_key") != stack_key:
            raise DefinitionError("stack_mismatch")
        stack = await db.get(Stack, op.stack_id)
        if stack is None or stack.node_id != node_id or stack.deleted_at is not None:
            raise DefinitionError("stack_mismatch")
        last = await bundles.latest(db, stack.id)
        previous = None
        if last is not None:
            try:
                previous = bundles.decrypt(keys, last)
            except (DecryptionError, ValueError):
                log.error(
                    "definition version %s of stack %s cannot be decrypted", last.version, stack.id
                )
        node = await db.get(Node, node_id)
        matched = stack.kind == StackKind.PORTAINER.value and stack.portainer_stack_id is not None
        return _Snapshot(
            op_params=params,
            stack_id=stack.id,
            stack_kind=stack.kind,
            portainer_instance_id=stack.portainer_instance_id if matched else None,
            portainer_stack_id=stack.portainer_stack_id if matched else None,
            node_instance_id=node.portainer_instance_id if node is not None else None,
            previous=previous,
        )


async def apply_result(
    runtime: Runtime,
    op_id: UUID,
    node_id: UUID,
    outcome: int,
    detail: str,
    result: pb.DefinitionResult | None,
) -> str:
    """Process the answer; returns the final operation status. Never raises for bad input: the
    operation fails with a code instead."""
    if outcome != pb.OPERATION_OUTCOME_SUCCEEDED or result is None:
        await store.finish(
            runtime, op_id, node_id, OperationStatus.FAILED, _failure_detail(outcome, detail)
        )
        return OperationStatus.FAILED.value
    try:
        snap = await _snapshot(runtime, op_id, node_id, result.stack_key)
        compose = compose_part(result) if snap.op_params.get("read_compose_files") else None
        docker = docker_part(result)
    except DefinitionError as err:
        await store.finish(runtime, op_id, node_id, OperationStatus.FAILED, err.code)
        return OperationStatus.FAILED.value
    previous = snap.previous or {}
    flags: dict[str, Any] = {"warnings": _warnings(list(result.warnings))}
    if result.working_dir_mixed:
        flags["working_dir_mixed"] = True
    read_files = bool(snap.op_params.get("read_compose_files"))
    single = snap.stack_kind == StackKind.CONTAINER.value
    drift = enum_name(pb.DefinitionDrift.DESCRIPTOR, result.drift)
    if result.drift == pb.DEFINITION_DRIFT_UNSPECIFIED:
        decided, extra = drift_table.decide(
            single_container=single,
            read_compose_files=read_files,
            missing_config_files=bool(set(result.missing_files) & set(result.config_files)),
            helper_failed=read_files and not result.files and not result.missing_files,
            services=[
                drift_table.ServiceHash(
                    h.service,
                    h.label_hash,
                    h.current_hash,
                    h.deployed_compose_version,
                    h.not_deployed,
                )
                for h in result.service_hashes
            ],
            helper_compose_version=result.compose_version,
        )
        drift = decided.value
        flags["warnings"].extend(w for w in extra if w not in flags["warnings"])
    if drift not in {d.value for d in DefinitionDrift}:
        drift = DefinitionDrift.UNKNOWN.value
    if snap.portainer_stack_id is not None:
        # Matched after this read was sent: Portainer keeps the files, so what the agent looked
        # for on the node says nothing about them.
        compose = None
    if single or not read_files or snap.portainer_stack_id is not None:
        drift = DefinitionDrift.NOT_APPLICABLE.value

    from_edge = False
    if compose is not None and snap.stack_kind == StackKind.COMPOSE.value:
        edge = await _edge_stack(runtime, snap, result, compose)
        if edge is not None:
            compose, from_edge = edge, True
            drift = DefinitionDrift.NOT_APPLICABLE.value

    portainer: dict[str, Any] | None = None
    portainer_ok = False
    if snap.portainer_instance_id is not None and snap.portainer_stack_id is not None:
        sync = runtime.portainer
        try:
            if sync is None:
                raise PortainerError("Portainer is not available", code="unavailable")
            portainer = await sync.stack_part(snap.portainer_instance_id, snap.portainer_stack_id)
            portainer_ok = True
            if portainer.get("additional_files"):
                flags["warnings"].append("additional_files")
        except PortainerError as err:
            log.warning("Portainer stack of %s could not be read: %s", snap.stack_id, err)
            flags["portainer_unreachable"] = True
            portainer = previous.get("portainer")

    if compose is not None and not compose["files"] and not compose["missing_files"]:
        # The helper could not read anything: keep the last files part.
        compose = previous.get("compose")
    if docker is None:
        docker = previous.get("docker")
    if (
        snap.stack_kind == StackKind.COMPOSE.value
        and drift == DefinitionDrift.MOVED.value
        and PORTAINER_PATH.match(result.working_dir or "")
    ):
        flags["portainer_hint"] = True

    if portainer_ok or from_edge:
        source = DefinitionSource.PORTAINER.value
    elif (
        compose is not None
        and drift == DefinitionDrift.NONE.value
        and snap.op_params.get("read_compose_files")
    ):
        source = DefinitionSource.COMPOSE_FILES.value
    else:
        source = DefinitionSource.DOCKER.value
    new_bundle = bundles.make(compose, portainer, docker)
    status = await store.save_definition(
        runtime,
        op_id=op_id,
        node_id=node_id,
        stack_id=snap.stack_id,
        bundle=new_bundle,
        source=source,
        drift=drift,
        flags=flags,
        compose_version=clean_text(result.compose_version, 64),
        signature=snap.op_params.get("signature"),
    )
    await _read_again_if_matched_meanwhile(runtime, snap)
    return status


async def _edge_stack(
    runtime: Runtime, snap: _Snapshot, result: pb.DefinitionResult, compose: dict[str, Any]
) -> dict[str, Any] | None:
    """The Compose part of an Edge Stack with its file from Portainer; None when the stack is
    none. While Portainer does not answer, the part of the last version read."""
    found = EDGE_PATH.search(compose["working_dir"])
    configs = compose["config_files"]
    if found is None or len(configs) != 1 or configs[0] not in compose["missing_files"]:
        return None
    if snap.node_instance_id is None or runtime.portainer is None:
        return None
    try:
        text = await runtime.portainer.edge_stack_file(
            snap.node_instance_id, int(found[1]), result.stack_key.partition(":")[2]
        )
    except PortainerError as err:
        log.warning("Edge Stack of %s could not be read: %s", snap.stack_id, err)
        before = (snap.previous or {}).get("compose")
        if not isinstance(before, dict) or before.get("working_dir") != compose["working_dir"]:
            return None
        return before if before.get("files") else None
    content = text.encode("utf-8")
    if len(content) > MAX_FILE:
        return None
    return {
        **compose,
        "missing_files": [p for p in compose["missing_files"] if p != configs[0]],
        "files": [*compose["files"], bundles.file_entry(configs[0], "compose", content)],
    }


async def _read_again_if_matched_meanwhile(runtime: Runtime, snap: _Snapshot) -> None:
    """The matching asks for a new read when it changes, but gets the one that was open: the
    stack would keep a definition from the wrong source until its containers change."""
    if runtime.portainer is None:
        return
    async with read_session(runtime.session_factory) as db:
        stack = await db.get(Stack, snap.stack_id)
        now = stack.portainer_stack_id if stack is not None else snap.portainer_stack_id
    if now != snap.portainer_stack_id:
        runtime.portainer.reread_soon([snap.stack_id])


def _failure_detail(outcome: int, detail: str) -> str:
    text = clean_text(detail, 200)
    name = enum_name(pb.OperationOutcome.DESCRIPTOR, outcome)
    return f"{name}: {text}" if text else name
