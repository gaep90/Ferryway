"""Reading and writing a destination row: secrets are a JSON object sealed with the
db-secrets key (associated data ``destinations:secrets:<id>``)."""

import json
from typing import Any

from ferryway_central.db.models_destinations import Destination
from ferryway_central.destinations import kinds
from ferryway_central.security import crypto
from ferryway_central.security.keys import KeySet


def stored_secrets(keys: KeySet, row: Destination) -> dict[str, str]:
    if row.secrets is None:
        return {}
    data: Any = json.loads(crypto.unseal(keys.db_secrets, row, "secrets"))
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def settings_of(keys: KeySet, row: Destination) -> kinds.Settings:
    return kinds.Settings(row.kind, row.root, dict(row.params), stored_secrets(keys, row))


def apply(keys: KeySet, row: Destination, s: kinds.Settings) -> None:
    """Write a validated form into the row (secrets sealed; none for ``local``)."""
    row.kind = s.kind
    row.root = s.root
    row.params = dict(s.params)
    if s.secrets:
        payload = json.dumps(s.secrets, sort_keys=True).encode("utf-8")
        crypto.seal(keys.db_secrets, row, "secrets", payload)
    else:
        row.secrets = None


def secret_flags(keys: KeySet, row: Destination) -> dict[str, bool]:
    """Which secret fields are stored (never their values)."""
    stored = stored_secrets(keys, row)
    return {f: bool(stored.get(f)) for f in kinds.SECRET_FIELDS.get(row.kind, ())}
