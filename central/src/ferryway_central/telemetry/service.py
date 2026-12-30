"""The weekly message and its sender. With telemetry off nothing leaves the central: the loop
only reads the settings."""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx2 as httpx
from pydantic import AwareDatetime
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central import __version__, clock, loops, settings_store
from ferryway_central.db.models import Node, NodeStatus, Stack, StackStatus
from ferryway_central.db.models_destinations import Destination
from ferryway_central.runtime import Runtime
from ferryway_central.settings_store import SettingDef

log = logging.getLogger(__name__)

FORMAT = 1
EVERY = timedelta(days=7)
RETRY = timedelta(days=1)
CHECK_EVERY = timedelta(hours=1)
TIMEOUT = 10.0

INSTALLATION = SettingDef[UUID | None]("telemetry.installation", UUID | None, None)
"""Random identifier; its presence is what "on" means."""
NEXT_AT = SettingDef[datetime | None]("telemetry.next_at", AwareDatetime | None, None)
LAST_SENT_AT = SettingDef[datetime | None]("telemetry.last_sent_at", AwareDatetime | None, None)


def receiver(runtime: Runtime) -> str | None:
    """``FERRYWAY_TELEMETRY_URL`` when it is an ``https`` address, else None."""
    url = runtime.settings.telemetry_url
    parts = urlsplit(url)
    return url if parts.scheme == "https" and parts.hostname else None


async def message(db: AsyncSession, installation: UUID | None) -> dict[str, Any]:
    """Everything that is sent. ``installation`` is null in the preview made while it is off."""
    nodes = await db.scalar(
        select(func.count()).select_from(Node).where(Node.status == NodeStatus.ACTIVE.value)
    )
    stacks = await db.scalar(
        select(func.count()).select_from(Stack).where(Stack.status == StackStatus.PRESENT.value)
    )
    kinds = await db.scalars(select(Destination.kind).distinct())
    return {
        "format": FORMAT,
        "installation": str(installation) if installation else None,
        "version": __version__,
        "nodes": nodes or 0,
        "stacks": stacks or 0,
        "destination_kinds": sorted(kinds),
    }


async def switch(db: AsyncSession, on: bool) -> bool:
    """Turn telemetry on (new identifier) or off (identifier deleted); whether it changed. The
    caller commits."""
    current = await settings_store.get(db, INSTALLATION)
    if on == (current is not None):
        return False
    await settings_store.set_value(db, INSTALLATION, uuid4() if on else None)
    await settings_store.set_value(db, NEXT_AT, None)
    await settings_store.set_value(db, LAST_SENT_AT, None)
    return True


class TelemetryService:
    def __init__(self, runtime: Runtime, *, transport: httpx.AsyncBaseTransport | None = None):
        self.runtime = runtime
        self.transport = transport
        self.stop = asyncio.Event()

    async def run(self) -> None:
        while not await loops.pause(self.stop, CHECK_EVERY):
            try:
                await self.sweep(clock.utcnow())
            except Exception:
                log.exception("telemetry could not be prepared")

    async def sweep(self, now: datetime) -> bool:
        """Send the message if it is on and due; whether it arrived."""
        url = receiver(self.runtime)
        if url is None:
            return False
        async with self.runtime.session_factory() as db:
            installation = await settings_store.get(db, INSTALLATION)
            due = await settings_store.get(db, NEXT_AT)
            if installation is None or (due is not None and now < due):
                return False
            body = await message(db, installation)
        sent = await self._send(url, body)
        async with self.runtime.session_factory() as db:
            # Switched off, or off and on again, meanwhile: these times are not its own.
            if await settings_store.get(db, INSTALLATION) == installation:
                await settings_store.set_value(db, NEXT_AT, now + (EVERY if sent else RETRY))
                if sent:
                    await settings_store.set_value(db, LAST_SENT_AT, now)
                await db.commit()
        return sent

    async def _send(self, url: str, body: dict[str, Any]) -> bool:
        kwargs: dict[str, Any] = {"transport": self.transport} if self.transport else {}
        try:
            async with (
                httpx.AsyncClient(
                    timeout=TIMEOUT, follow_redirects=False, trust_env=False, **kwargs
                ) as http,
                http.stream("POST", url, json=body, headers={"User-Agent": "ferryway"}) as answer,
            ):
                return bool(answer.is_success)  # the body is never read
        except httpx.HTTPError:
            log.info("telemetry was not delivered; next try in a day")
            return False
