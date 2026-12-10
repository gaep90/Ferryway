"""Fixtures for the catalog and recovery tests: a populated database, restic, destinations.

All values are fake test values; host names use example.test, addresses RFC 5737 ranges.
"""

import os
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central import clock, settings_store
from ferryway_central.db.models import (
    AuditEntry,
    Certificate,
    Component,
    DefinitionVersion,
    InstanceLease,
    LoginState,
    MfaChallenge,
    Node,
    Operation,
    PortainerInstance,
    Setting,
    Stack,
    TotpCredential,
    User,
    UserSession,
)
from ferryway_central.recovery import compare, locations
from ferryway_central.recovery.locations import DestinationAccess
from ferryway_central.security import crypto, keys, pki

RESTIC = os.environ.get("FERRYWAY_TEST_RESTIC")
needs_restic = pytest.mark.skipif(
    not RESTIC, reason="restic not available (run ./dev py-test-restic)"
)

MASTER = bytes(range(32))
TOTP_SECRET = b"JBSWY3DPEHPK3PXP-test-only"
API_KEY = b"ptr_test-only-portainer-key"
DEFINITION = b"services:\n  app:\n    image: example.test/app:1\n"


def keyset() -> keys.KeySet:
    return keys.KeySet(MASTER)


async def populate(sessions: async_sessionmaker[AsyncSession], ks: keys.KeySet) -> dict[str, Any]:
    """One of everything: users with sealed TOTP, CA, node, certificate, stack, component,
    definition, Portainer instance, operations, audit, settings, and the excluded tables."""
    now = clock.utcnow()
    async with sessions() as s:
        user = User(username="Admin-Example", role="admin", language="it")
        s.add(user)
        await s.flush()
        totp = TotpCredential(user_id=user.id, confirmed_at=now, last_used_step=42)
        crypto.seal(ks.db_secrets, totp, "secret", TOTP_SECRET)
        s.add(totp)
        ca = pki.create_ca()
        ca_row = await pki.store_ca(s, ks.db_secrets, ca)
        node = Node(name="node-example", docker_version="29.1.0", connected=True, last_seen_at=now)
        s.add(node)
        await s.flush()
        s.add(
            Certificate(
                node_id=node.id,
                serial="0abc",
                fingerprint_sha256="ab" * 32,
                not_before=now,
                not_after=now + timedelta(days=90),
                status="active",
            )
        )
        portainer = PortainerInstance(
            name="portainer-example", url="https://portainer.example.test"
        )
        crypto.seal(ks.db_secrets, portainer, "api_key", API_KEY)
        s.add(portainer)
        stack = Stack(
            node_id=node.id,
            key="compose:app",
            kind="compose",
            name="app",
            definition_flags={"files": ["compose.yaml"], "nested": {"a": [1, 2]}},
            has_database_override=False,
        )
        s.add(stack)
        await s.flush()
        s.add(Component(stack_id=stack.id, kind="volume", key="app_data", summary={"size": 12}))
        definition = DefinitionVersion(
            stack_id=stack.id,
            version=1,
            source="compose_files",
            content_hmac="cd" * 32,
            size_bytes=len(DEFINITION),
        )
        crypto.seal(ks.db_secrets, definition, "content", DEFINITION)
        s.add(definition)
        s.add(
            Operation(
                type="inventory",
                node_id=node.id,
                status="running",
                requested_by="system",
                deadline_at=now + timedelta(minutes=5),
            )
        )
        s.add(AuditEntry(actor="system", action="node.enroll", outcome="success", at=now))
        s.add(UserSession(user_id=user.id, token_hash="ef" * 32))
        s.add(MfaChallenge(user_id=user.id, purpose="login", expires_at=now))
        s.add(LoginState(user_id=user.id, failed_count=2))
        s.add(InstanceLease(id=1, holder=UUID(int=7), heartbeat_at=now))
        await settings_store.set_value(s, settings_store.SETUP_COMPLETED, True)
        await settings_store.set_value(s, settings_store.AGENT_HOST, "central.example.test")
        await settings_store.set_value(s, settings_store.AGENT_PORT, 8443)
        s.add(Setting(key="setup.step", value="finish"))
        s.add(Setting(key="catalog.state", value={"targets": {}}))
        s.add(Setting(key="recovery.report", value={"x": 1}))
        await s.commit()
        return {
            "user_id": user.id,
            "node_id": node.id,
            "stack_id": stack.id,
            "ca_fingerprint": pki.fingerprint(ca.cert),
            "ca_id": ca_row.id,
        }


async def rows(sessions: async_sessionmaker[AsyncSession], model: Any) -> list[Any]:
    async with sessions() as s:
        return list(await s.scalars(select(model)))


def local_access(path: Path, *, destination_id: str | None = "dest-1") -> DestinationAccess:
    return DestinationAccess(
        kind="local",
        params={"path": str(path)},
        root="ferryway",
        destination_id=destination_id,
        label="local test destination",
    )


@pytest.fixture
def destination_dir(tmp_path: Path) -> Path:
    path = tmp_path / "destination"
    path.mkdir()
    return path


@pytest.fixture
def restic_on_path(monkeypatch: pytest.MonkeyPatch) -> str:
    """Put the test restic binary first on PATH (the central finds restic on PATH)."""
    assert RESTIC is not None
    monkeypatch.setenv("PATH", str(Path(RESTIC).parent) + os.pathsep + os.environ["PATH"])
    return RESTIC


@pytest.fixture
def registry_reset() -> Iterator[None]:
    """Leave the provider registries as they were."""
    yield
    locations.set_destinations_provider(None)
    compare._expected_providers.clear()


def provide_destinations(*accesses: DestinationAccess) -> None:
    async def provider(_session: AsyncSession, _keys: keys.KeySet) -> list[DestinationAccess]:
        return list(accesses)

    locations.set_destinations_provider(provider)
