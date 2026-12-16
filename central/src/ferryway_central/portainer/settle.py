"""Wait for a stack Portainer may still be deploying (stage 10, shared with the phase 2
migration).

Portainer 2.45 answers ``POST /api/stacks/create/standalone/string`` before ``compose up`` has
run: the stack is stored with ``Status`` 3 (deploying), then turns active (1) or failed (4)
(stage 10 central design; ``portainer/client.py``). A caller that stops, deletes or starts
anything after a create must first know that Portainer will not start the stack later.
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ferryway_central.clock import utcnow
from ferryway_central.portainer.client import (
    STACK_DEPLOY_FAILED,
    STACK_DEPLOYING,
    PortainerError,
)

DEPLOYED = "deployed"
FAILED = "failed"
ABSENT = "absent"
UNKNOWN = "unknown"


async def settle_stack(
    sync: Any,
    access: Any,
    endpoint: int,
    name: str,
    stack_id: int | None,
    limit: timedelta,
    *,
    sent_at: datetime | None = None,
    trust_after: timedelta | None = None,
    check: Callable[[], None] = lambda: None,
) -> str:
    """``deployed``, ``failed``, ``absent`` (no such stack), or ``unknown``: still deploying,
    or no answer, when ``limit`` is reached. The stack is read by id, or by name on the
    environment when the create's answer was lost. By name, "no such stack" counts only once
    ``trust_after`` (default ``limit``) has passed since the latest create (``sent_at``;
    unknown: never): Portainer may not have stored a create it is still processing.
    ``check()`` runs before every read (it raises to stop the wait, e.g. at shutdown)."""
    if sync is None:
        return UNKNOWN
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit.total_seconds()
    pause = 0.25
    while True:
        check()
        status: int | None = None
        try:
            async with sync.client(access) as client:
                if stack_id is not None:
                    status = (await client.stack(stack_id)).status
                else:
                    found = [s for s in await client.stacks(endpoint) if s.name == name]
                    if not found:
                        wait = limit if trust_after is None else trust_after
                        if sent_at is not None and utcnow() - sent_at >= wait:
                            return ABSENT
                        status = STACK_DEPLOYING  # maybe not stored yet: as deploying
                    else:
                        status = found[0].status
        except PortainerError as err:
            if err.code == "not_found":
                return ABSENT
        if status == STACK_DEPLOY_FAILED:
            return FAILED
        if status is not None and status != STACK_DEPLOYING:
            return DEPLOYED
        if loop.time() >= deadline:
            return UNKNOWN
        await asyncio.sleep(pause)
        pause = min(2.0, pause * 2)
