"""The address each node reaches the central at. There are two: the one of the setup wizard,
inside the network, and a public one for the nodes outside it (owner decision of 30 Dec). Each
has its own port: from outside 443 is usual, forwarded to the agent port without ending TLS.

The agent keeps the address it was enrolled with, and refuses repositories elsewhere.
"""

import asyncio
import socket
import ssl
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import settings_store
from ferryway_central.db.models import EnrollmentToken, Node
from ferryway_central.nodes.commands import agent_url
from ferryway_central.security import pki

CHECK_TIMEOUT = 8.0


async def of_agents(db: AsyncSession, *, remote: bool) -> tuple[str, int] | None:
    """Host and port for a node inside the network, or outside it; None when not set."""
    port: int | None
    if remote:
        host = await settings_store.get(db, settings_store.AGENT_PUBLIC_HOST)
        port = await settings_store.get(db, settings_store.AGENT_PUBLIC_PORT)
    else:
        host = await settings_store.get(db, settings_store.AGENT_HOST)
        port = await settings_store.get(db, settings_store.AGENT_PORT)
    return (host, port) if host and port else None


async def repository_url(
    db: AsyncSession, node_id: UUID | None, destination_id: UUID, repository_id: UUID
) -> str:
    """``https://<address of the node>/repo/<destination>/<repository>/``."""
    node = await db.get(Node, node_id) if node_id is not None else None
    found = await of_agents(db, remote=node is not None and bool(node.remote))
    base = agent_url(*(found or ("localhost", 443))).removesuffix(":443")
    return f"{base}/repo/{destination_id}/{repository_id}/"


async def remote_nodes(db: AsyncSession, now: datetime) -> int:
    """Nodes that use the public address, and the commands given out that hold it."""
    waiting = int(
        await db.scalar(
            select(func.count())
            .select_from(EnrollmentToken)
            .where(
                EnrollmentToken.remote.is_(True),
                EnrollmentToken.used_at.is_(None),
                EnrollmentToken.expires_at > now,
            )
        )
        or 0
    )
    return waiting + int(
        await db.scalar(
            select(func.count())
            .select_from(Node)
            .where(Node.remote.is_(True), Node.deleted_at.is_(None))
        )
        or 0
    )


async def check(host: str, port: int, ca: pki.CaMaterial) -> str:
    """Who answers at the public address, seen from the central: ``ok`` when it is this
    central's agent port; ``name_not_found``, ``unreachable`` or ``other_certificate`` (a proxy
    that ends TLS, or another service). A router may refuse connections from inside to its own
    public address: anything but ``other_certificate`` can still work from outside."""
    context = ssl.create_default_context(cadata=ca.cert_pem)
    try:
        async with asyncio.timeout(CHECK_TIMEOUT):
            _, writer = await asyncio.open_connection(host, port, ssl=context, server_hostname=host)
    except socket.gaierror:
        return "name_not_found"
    except ssl.SSLError:  # before OSError, its base class
        return "other_certificate"
    except OSError:  # TimeoutError included
        return "unreachable"
    writer.close()
    return "ok"


async def upload_limit_kib(db: AsyncSession, node_id: UUID | None) -> int:
    """What the node may send, in the KiB per second restic takes; 0: no limit."""
    node = await db.get(Node, node_id) if node_id is not None else None
    megabits = node.upload_limit_mbit if node is not None else None
    return megabits * 1_000_000 // 8 // 1024 if megabits else 0
