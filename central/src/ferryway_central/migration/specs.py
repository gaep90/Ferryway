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
from ferryway_central.security import crypto

COLUMN = "network_specs"


def of_result(msg: pb.OperationResult) -> dict[str, bytes]:
    return {
        n.spec.name: n.spec.SerializeToString()
        for n in msg.migration_source_check.networks
        if n.spec.name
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
