"""The exact settings of the stack's networks (``migration.source.check``): labels and driver
options may hold a credential, like the stack's definition. They go to the new node in two
frames (``migration.check``, ``restore.network.create``) and are stored only sealed, in
``stack_migrations.network_specs``: never in an operation's result nor in ``preflight``, which
observers and the catalog read."""

import base64
import json
from typing import Any

from ferryway_central.db.models_migration import StackMigration
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
from ferryway_central.restores import plan as rplan
from ferryway_central.security import crypto

COLUMN = "network_specs"


def of_result(msg: pb.OperationResult) -> dict[str, bytes]:
    return {
        n.spec.name: n.spec.SerializeToString()
        for n in msg.migration_source_check.networks
        if n.spec.name
    }


def docker_subnet(spec: pb.RestoreNetworkCreateParams, fixed: set[str]) -> bool:
    """The subnet looks like Docker's own choice and no container has a fixed address in it
    (``fixed``: the networks where one has): the stack does not depend on it."""
    return spec.name not in fixed and rplan.docker_chose(
        spec.driver, [(p.subnet, p.ip_range) for p in spec.ipam]
    )


def moved_subnets(facts: dict[str, Any]) -> set[str]:
    """The networks made with another subnet, which the user accepts (row
    ``networks.new_subnet``): Docker chose the one they have, and on the new node another network
    has it."""
    chosen = {
        str((n.get("spec") or {}).get("name"))
        for n in (facts.get("source") or {}).get("networks") or []
        if n.get("docker_subnet")
    }
    return {
        str(n.get("name"))
        for n in (facts.get("arrival") or {}).get("networks") or []
        if n.get("status") == "subnet_overlap" and n.get("name") in chosen
    }


def store(keys: Any, mig: StackMigration, specs: dict[str, bytes]) -> None:
    if not specs:
        mig.network_specs = None
        return
    doc = {name: base64.b64encode(raw).decode() for name, raw in specs.items()}
    crypto.seal(keys.db_secrets, mig, COLUMN, json.dumps(doc).encode())


def read(keys: Any, mig: StackMigration) -> dict[str, pb.RestoreNetworkCreateParams]:
    if mig.network_specs is None:
        return {}
    out = {}
    for name, raw in json.loads(crypto.unseal(keys.db_secrets, mig, COLUMN)).items():
        spec = pb.RestoreNetworkCreateParams()
        spec.ParseFromString(base64.b64decode(raw))
        out[str(name)] = spec
    return out


def wanted(keys: Any, mig: StackMigration) -> dict[str, pb.RestoreNetworkCreateParams]:
    """The settings for the new node. The project's own network goes without the subnet that
    Docker had chosen for it (:func:`docker_subnet`): on the new node that subnet is often another
    network's. An external one is asked for as it is (other things of the node may know its
    subnet), and goes without only when :func:`moved_subnets` says so."""
    source = ((mig.preflight or {}).get("facts") or {}).get("source") or {}
    own = {
        str((n.get("spec") or {}).get("name"))
        for n in source.get("networks") or []
        if not n.get("external")
    }
    fixed = {str(a.get("network")) for a in source.get("fixed_addresses") or []}
    out = read(keys, mig)
    for name in own:
        spec = out.get(name)
        if spec is not None and docker_subnet(spec, fixed):
            del spec.ipam[:]
    return out


def with_parent(
    spec: pb.RestoreNetworkCreateParams, choice: str | None, arrival: dict[str, Any] | None
) -> pb.RestoreNetworkCreateParams | None:
    """The settings with the parent the new node checked for the user's ``choice``: the agent
    alone decides about VLAN numbers. None: that choice was not checked, so nothing is created."""
    out = pb.RestoreNetworkCreateParams()
    out.CopyFrom(spec)
    if not choice or not spec.options.get("parent"):
        return out
    for n in (arrival or {}).get("networks") or []:
        checked = str(n.get("parent") or "")
        if n.get("name") == spec.name and (checked == choice or checked.startswith(f"{choice}.")):
            out.options["parent"] = checked
            return out
    return None
