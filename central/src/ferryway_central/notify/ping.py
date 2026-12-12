"""The round heartbeat ping (specification, "Pianificazione": battito), for the scheduling stage.

At the end of a round the central calls a configurable address so an external monitor knows the
backups ran. The success URL is called only when every stack of the round succeeded (owner
decision of 10 Dec); otherwise the optional failure URL is called, or nothing: the missing ping
makes the monitor raise its own alarm, also when the central is down. Push monitors work this
way, for example Uptime Kuma's Push monitor (``/api/push/<token>``), which waits for a call
within an interval.

The URLs carry the monitor's token: they are secrets. They are never logged, returned by the
API or put in an error; the scheduling stage stores them sealed. Each call is a ``GET`` with a
10 s timeout, no redirects and no proxy from the environment; success is any 2xx. Each attempt
also has an overall deadline of 12 s (slow headers cannot hold it longer). A failed call is
retried after 10 s, 30 s and 90 s.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta

import httpx2 as httpx

from ferryway_central.notify.channels import ChannelError, check_url
from ferryway_central.notify.senders import DEADLINE, TIMEOUT, USER_AGENT, error_code, quiet

log = logging.getLogger(__name__)

RETRY_WAITS = (timedelta(seconds=10), timedelta(seconds=30), timedelta(seconds=90))


class PingUrlError(ValueError):
    """A ping URL that is not ``http``/``https`` with a host (the message never repeats it)."""


def validate_ping_url(url: str) -> str:
    try:
        return check_url(url)
    except ChannelError:
        raise PingUrlError("the ping URL must be http or https with a host") from None


@dataclass(frozen=True)
class PingResult:
    called: bool
    """False when there was nothing to call (failed round without a failure URL)."""
    ok: bool
    attempts: int = 0
    error: str | None = None


async def _once(
    url: str, transport: httpx.AsyncBaseTransport | None, deadline: float = DEADLINE
) -> str | None:
    kwargs = {"transport": transport} if transport is not None else {}
    try:
        with quiet():
            async with (
                asyncio.timeout(deadline),
                httpx.AsyncClient(
                    timeout=TIMEOUT,
                    follow_redirects=False,
                    trust_env=False,
                    headers={"User-Agent": USER_AGENT},
                    **kwargs,  # type: ignore[arg-type]
                ) as client,
            ):
                response = await client.send(client.build_request("GET", url), stream=True)
                await response.aclose()  # the body is not needed
    except Exception as err:  # every failure becomes a fixed code (the URL is a secret)
        return error_code(err)
    if 200 <= response.status_code < 300:
        return None
    if 300 <= response.status_code < 400:
        return "redirect"
    return f"http_{response.status_code}"


async def ping(
    url: str,
    *,
    waits: Sequence[timedelta] = RETRY_WAITS,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> PingResult:
    """Call ``url`` with retries; returns the outcome with a fixed error code (``timeout``,
    ``unreachable``, ``tls``, ``redirect``, ``http_<status>``, ``other``). Raises only
    :class:`PingUrlError` for a URL that is not valid."""
    validate_ping_url(url)
    attempts = 0
    error: str | None = None
    for wait in (timedelta(0), *waits):
        if wait:
            await sleep(wait.total_seconds())
        attempts += 1
        error = await _once(url, transport)
        if error is None:
            return PingResult(True, True, attempts)
    log.warning("heartbeat ping failed after %d attempts: %s", attempts, error)
    return PingResult(True, False, attempts, error)


async def round_ping(
    success_url: str | None,
    failure_url: str | None,
    *,
    succeeded: bool,
    waits: Sequence[timedelta] = RETRY_WAITS,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> PingResult:
    """The ping at the end of a round: the success URL when every stack succeeded, else the
    failure URL when set, else nothing."""
    url = success_url if succeeded else failure_url
    if not url:
        return PingResult(False, True)
    return await ping(url, waits=waits, transport=transport, sleep=sleep)
