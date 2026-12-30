"""Sending one message to a channel: Telegram and webhook here (``httpx2``), email in
:mod:`ferryway_central.notify.mail`.

- Telegram (Bot API, core.telegram.org/bots/api): ``POST <api>/bot<token>/sendMessage`` with JSON
  ``chat_id`` and ``text`` (1-4096 characters), no ``parse_mode`` (plain text: names need no
  escaping), link previews off. Success is HTTP 200 with ``"ok": true``; on HTTP 429
  ``parameters.retry_after`` gives the seconds to wait.
- Webhook: the configured method, URL and headers; the body template rendered with the
  message values; optional HMAC-SHA256 signature over ``<timestamp>.<body bytes>`` in
  ``X-Ferryway-Signature: sha256=<hex>`` with ``X-Ferryway-Timestamp``. Success is any 2xx.

Both: 10 s timeout per connect, read or write, and an overall deadline of 12 s for the whole
request with its response (a receiver that answers one byte at a time cannot hold the worker),
no redirects (a 3xx fails), no proxy or ``.netrc`` from the environment, at most 64 KiB of the
response read. A ``retry_after`` (Telegram body or ``Retry-After`` header, in seconds) counts
only when it is a finite number above 0, and is capped at one hour. Failures are fixed codes:
exception texts, URLs and response bodies are never stored or logged, and ``httpx2``'s request
log line (which carries the URL, and so the Telegram token) is dropped while a channel request
runs.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import math
import ssl
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx2 as httpx

from ferryway_central.clock import utcnow
from ferryway_central.notify import mail
from ferryway_central.notify.channels import (
    CONTENT_TYPES,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    Config,
    EmailConfig,
    TelegramConfig,
    WebhookConfig,
    render_body,
)

TIMEOUT = 10.0
DEADLINE = TIMEOUT + 2.0
"""Overall limit of one request with its response (``TIMEOUT`` applies to each phase only).
Below ``loops.STOP_TIMEOUT`` (15 s): a send in progress at shutdown ends before the loop is
cancelled."""
MAX_RETRY_AFTER = 3600.0
"""The longest ``retry_after`` honoured, in seconds."""
MAX_RESPONSE = 64 * 1024
TELEGRAM_MAX_TEXT = 4096
USER_AGENT = "Ferryway"

_quiet = contextvars.ContextVar("ferryway_quiet_http", default=False)


class _QuietFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _quiet.get()


_FILTER = _QuietFilter()
logging.getLogger("httpx2").addFilter(_FILTER)


@contextlib.contextmanager
def quiet() -> Iterator[None]:
    """Drop ``httpx2`` log records in this context (they carry request URLs)."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


@dataclass(frozen=True)
class Message:
    """What a channel receives. Every value is safe to send (names, ids, times)."""

    event: str
    severity: str
    state: str  # open | resolved | test
    title: str
    text: str
    node: str = ""
    stack: str = ""
    link: str = ""
    alert_id: str = ""
    time: str = ""

    def values(self) -> dict[str, str]:
        return {
            "event": self.event,
            "severity": self.severity,
            "state": self.state,
            "title": self.title,
            "message": self.text,
            "node": self.node,
            "stack": self.stack,
            "link": self.link,
            "alert_id": self.alert_id,
            "time": self.time,
        }


@dataclass(frozen=True)
class Result:
    ok: bool
    error: str | None = None
    retry_after: float | None = None


@dataclass
class Sender:
    """Sends messages; ``transport`` replaces the network (tests use a local server instead)."""

    transport: httpx.AsyncBaseTransport | None = None
    timeout: float = TIMEOUT
    deadline: float = DEADLINE
    smtp_context: ssl.SSLContext | None = None
    """Replaces the system's certificate authorities for email (tests)."""

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {}
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": USER_AGENT},
            **kwargs,
        )

    async def send(self, cfg: Config, message: Message) -> Result:
        if isinstance(cfg, EmailConfig):
            error = await mail.send(
                cfg,
                message.text,
                every_recipient=message.state == "test",
                timeout=self.timeout,
                deadline=self.deadline,
                context=self.smtp_context,
            )
            return Result(error is None, error)
        with quiet():
            try:
                async with asyncio.timeout(self.deadline), self._client() as client:
                    if isinstance(cfg, TelegramConfig):
                        return await _telegram(client, cfg, message)
                    return await _webhook(client, cfg, message)
            except Exception as err:  # every failure becomes a fixed code
                return Result(False, error_code(err))


def error_code(err: BaseException) -> str:
    cause: BaseException | None = err
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return "tls"
        cause = cause.__cause__ or cause.__context__
    if isinstance(err, httpx.TimeoutException | TimeoutError):  # TimeoutError: the deadline
        return "timeout"
    if isinstance(err, httpx.TransportError):
        return "unreachable"
    return "other"


async def _read(response: httpx.Response) -> bytes:
    data = b""
    async for chunk in response.aiter_bytes():
        data += chunk
        if len(data) >= MAX_RESPONSE:
            break
    return data[:MAX_RESPONSE]


async def _request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
) -> tuple[int, bytes, httpx.Headers]:
    request = client.build_request(method, url, headers=headers, content=body)
    response = await client.send(request, stream=True)
    try:
        data = await _read(response)
    finally:
        await response.aclose()
    return response.status_code, data, response.headers


def _status_error(status: int) -> str:
    if 300 <= status < 400:
        return "redirect"
    return f"http_{status}"


def _seconds(value: object) -> float | None:
    """A wait in seconds: finite and above 0 (``nan``, ``inf``, ``1e999`` are ignored), capped
    at :data:`MAX_RETRY_AFTER`."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        seconds = float(value)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(seconds, MAX_RETRY_AFTER)


def _retry_after(data: bytes, headers: httpx.Headers) -> float | None:
    """Telegram's ``parameters.retry_after``, else the ``Retry-After`` header (seconds)."""
    try:
        body = json.loads(data)
    except Exception:  # not JSON (or nested too deep): the header may still say
        body = None
    if isinstance(body, dict) and isinstance(body.get("parameters"), dict):
        seconds = _seconds(body["parameters"].get("retry_after"))
        if seconds is not None:
            return seconds
    return _seconds(headers.get("retry-after", "").strip())


async def _telegram(client: httpx.AsyncClient, cfg: TelegramConfig, message: Message) -> Result:
    url = f"{cfg.api_url}/bot{cfg.token}/sendMessage"
    payload = {
        "chat_id": cfg.chat_id,
        "text": message.text[:TELEGRAM_MAX_TEXT],
        "link_preview_options": {"is_disabled": True},
    }
    status, data, headers = await _request(
        client,
        "POST",
        url,
        {"Content-Type": "application/json"},
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    if status == 200:
        try:
            ok = json.loads(data).get("ok") is True
        except (ValueError, AttributeError):
            ok = False
        return Result(True) if ok else Result(False, "telegram_refused")
    if status == 429:
        return Result(False, "http_429", _retry_after(data, headers))
    if status in (400, 401, 403, 404):
        return Result(False, "telegram_refused")
    return Result(False, _status_error(status))


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """``sha256=<hex>`` of HMAC-SHA256(secret, ``<timestamp>.`` + body)."""
    mac = hmac.new(secret.encode("utf-8"), str(timestamp).encode() + b"." + body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


async def _webhook(client: httpx.AsyncClient, cfg: WebhookConfig, message: Message) -> Result:
    headers = {h.name: h.value for h in cfg.headers}
    body: bytes | None = None
    if cfg.method != "GET":
        body = render_body(cfg.body_template, cfg.body_format, message.values())
        if not any(name.lower() == "content-type" for name in headers):
            headers["Content-Type"] = CONTENT_TYPES[cfg.body_format]
    if cfg.hmac_secret:
        timestamp = int(utcnow().timestamp())  # the time of this request, for replay checks
        headers[TIMESTAMP_HEADER] = str(timestamp)
        headers[SIGNATURE_HEADER] = sign(cfg.hmac_secret, timestamp, body or b"")
    status, data, response_headers = await _request(client, cfg.method, cfg.url, headers, body)
    if 200 <= status < 300:
        return Result(True)
    if status == 429:
        return Result(False, "http_429", _retry_after(data, response_headers))
    return Result(False, _status_error(status))
