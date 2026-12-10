"""Node tables: partial unique indexes (both databases), enrolment races, commands, serials."""

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ferryway_central.channel import protocol
from ferryway_central.clock import utcnow
from ferryway_central.db.models import Certificate, EnrollmentToken, Node
from ferryway_central.nodes import commands, enrollment
from ferryway_central.security import pki
from tests.agents import new_csr


def _cert(node_id: UUID, n: int, status: str) -> Certificate:
    now = utcnow()
    return Certificate(
        node_id=node_id,
        serial=f"{n:x}",
        fingerprint_sha256=f"{n:064x}",
        not_before=now,
        not_after=now + timedelta(days=90),
        status=status,
    )


async def test_one_active_certificate_per_node(session: AsyncSession) -> None:
    node = Node(name="node-example", status="active", connected=False)
    session.add(node)
    await session.flush()
    session.add_all([_cert(node.id, 1, "active"), _cert(node.id, 2, "superseded")])
    session.add_all([_cert(node.id, 3, "superseded"), _cert(node.id, 4, "pending")])
    await session.commit()
    session.add(_cert(node.id, 5, "active"))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()
    other = Node(name="node-other", status="active", connected=False)
    session.add(other)
    await session.flush()
    session.add(_cert(other.id, 6, "active"))
    await session.commit()


async def test_node_name_unique_among_live_nodes(session: AsyncSession) -> None:
    session.add(Node(name="node-example", status="revoked", connected=False, deleted_at=utcnow()))
    session.add(Node(name="node-example", status="revoked", connected=False, deleted_at=utcnow()))
    session.add(Node(name="node-example", status="active", connected=False))
    await session.commit()
    session.add(Node(name="node-example", status="active", connected=False))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_concurrent_enrolment_with_one_token(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ca = pki.create_ca()
    now = utcnow()
    async with session_factory() as db:
        new = await enrollment.create_token(db, name="node-example", created_by=None, now=now)
        await db.commit()
    info = enrollment.AgentInfo("node-example", "0.0.0", "29.1.0", "ID", "amd64")

    async def attempt() -> bool:
        async with session_factory() as db:
            try:
                await enrollment.enroll(
                    db,
                    ca=ca,
                    token=new.token,
                    csr_pem=new_csr()[1],
                    info=info,
                    lifetime=timedelta(days=90),
                    now=now,
                )
                await db.commit()
                return True
            except (enrollment.EnrollmentRefusedError, IntegrityError):
                await db.rollback()
                return False

    results = await asyncio.gather(attempt(), attempt(), attempt())
    assert sorted(results) == [False, False, True]
    async with session_factory() as db:
        assert len(list(await db.scalars(select(Node)))) == 1
        token = await db.scalar(select(EnrollmentToken))
        assert token is not None and token.node_id is not None
    assert "token=" not in repr(new) and new.token not in repr(new)


def test_commands() -> None:
    url = commands.agent_url("central.example.test", 8443)
    assert url == "https://central.example.test:8443"
    assert commands.agent_url("2001:db8::1", 8443) == "https://[2001:db8::1]:8443"
    line = commands.run_command(
        image="ferryway-agent:dev",
        central_url=url,
        token="abc_-1",  # noqa: S106 - fake test value
        ca_fingerprint="ab" * 32,
    )
    assert line.startswith("docker run -d --name ferryway-agent ")
    assert line.endswith(" ferryway-agent:dev")
    assert "FERRYWAY_ENROLL_TOKEN=abc_-1" in line
    assert commands.removal_command() == (
        "docker rm -f ferryway-agent && docker volume rm ferryway-agent-state"
    )


def test_serials_and_names() -> None:
    serials = {pki.random_serial() for _ in range(200)}
    assert len(serials) == 200 and all(0 < s < 2**128 for s in serials)
    assert pki.parse_serial("0A:bc") == 0xABC
    assert pki.parse_serial("xyz") is None and pki.parse_serial("") is None
    assert pki.serial_hex(0xABC) == "abc"
    for good in ("node-example", "n1", "web.example_2"):
        assert enrollment.check_name(good) == good
    for bad in ("", "-node", "node example", "x" * 65, "nodé"):
        with pytest.raises(enrollment.NodeError):
            enrollment.check_name(bad)


def test_protocol_negotiation() -> None:
    assert protocol.negotiate([1]) == 1
    assert protocol.negotiate([0, 1, 2]) == 1
    assert protocol.negotiate([2]) is None
    assert protocol.negotiate([]) is None
    with pytest.raises(protocol.ProtocolError):
        protocol.decode(b"\xff\xff")
    with pytest.raises(protocol.ProtocolError):
        protocol.decode(b"")
