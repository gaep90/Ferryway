"""Channel parameters: validation, the sealed blob, the values that may be shown, and the
webhook body template.

The whole parameter set of a channel is one JSON document sealed into
``alert_channels.config`` (AES-GCM, db-secrets key, associated data
``alert_channels:config:<id>``). Shown back (``summary``): the Telegram chat id and API server,
the webhook method, ``scheme://host[:port]`` of the URL, header names, body format and template,
and whether a token or signing secret is set; of an email channel everything but the password.
Never: the bot token, the URL path and query, header values, the signing secret, the password.
"""

import json
import re
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ferryway_central.db.models_alerts import AlertChannel, ChannelKind
from ferryway_central.security import crypto

TELEGRAM_API = "https://api.telegram.org"
MAX_HEADERS = 20
MAX_TEMPLATE = 8192
PLACEHOLDERS = (
    "event",
    "severity",
    "state",
    "title",
    "message",
    "node",
    "stack",
    "link",
    "alert_id",
    "time",
)
"""Webhook body placeholders, written ``{{name}}``."""
DEFAULT_TEMPLATE = (
    '{"event": "{{event}}", "severity": "{{severity}}", "state": "{{state}}", '
    '"title": "{{title}}", "message": "{{message}}", "link": "{{link}}"}'
)
CONTENT_TYPES = {
    "json": "application/json",
    "form": "application/x-www-form-urlencoded",
    "text": "text/plain; charset=utf-8",
}
SIGNATURE_HEADER = "X-Ferryway-Signature"
TIMESTAMP_HEADER = "X-Ferryway-Timestamp"
_RESERVED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        SIGNATURE_HEADER.lower(),
        TIMESTAMP_HEADER.lower(),
    }
)
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
_PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_TOKEN = re.compile(r"^[0-9]{1,20}:[A-Za-z0-9_-]{10,200}$")
_ADDRESS = re.compile(
    r"^(?=.{3,254}$)[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$"
)
_MAIL_HOST = re.compile(r"^[A-Za-z0-9.:_-]{1,253}$")
MAX_RECIPIENTS = 20
SMTP_PORTS = {"starttls": 587, "tls": 465, "none": 25}
_CHAT = re.compile(r"^(-?[0-9]{1,20}|@[A-Za-z0-9_]{4,64})$")


class ChannelError(Exception):
    """Invalid channel values. ``code`` is stable; the message never repeats a value."""

    def __init__(self, message: str, *, code: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Header(_Strict):
    name: str
    value: str


class TelegramConfig(_Strict):
    token: str
    chat_id: str
    api_url: str = TELEGRAM_API


class WebhookConfig(_Strict):
    url: str
    method: Literal["POST", "PUT", "PATCH", "GET"] = "POST"
    headers: list[Header] = Field(default_factory=list)
    body_format: Literal["json", "form", "text"] = "json"
    body_template: str = DEFAULT_TEMPLATE
    hmac_secret: str | None = None


class EmailConfig(_Strict):
    host: str
    port: int
    security: Literal["starttls", "tls", "none"] = "starttls"
    username: str | None = None
    password: str | None = None
    sender: str
    recipients: list[str]


Config = TelegramConfig | WebhookConfig | EmailConfig


def check_url(url: str, *, query: bool = True) -> str:
    """An ``http``/``https`` URL with a host; raises :class:`ChannelError`."""
    if not url or len(url) > 2048 or any(ch.isspace() for ch in url):
        raise ChannelError("the URL is not valid", code="channel_invalid")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        raise ChannelError("the URL is not valid", code="channel_invalid") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.fragment:
        raise ChannelError("the URL must be http or https with a host", code="channel_invalid")
    if not query and (parts.query or parts.username or parts.password):
        raise ChannelError("the URL is not valid", code="channel_invalid")
    return url


def url_hint(url: str) -> str:
    """``scheme://host[:port]``: what may be shown of a URL."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


def origin(url: str) -> tuple[str, str, int | None]:
    """``(scheme, host, port)`` of a URL, the port made explicit for http and https: where
    the stored secrets of a channel are sent."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = {"http": 80, "https": 443}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port


def address(url: str) -> tuple[str, str, int | None, str, str]:
    """Where the stored secrets of a channel are sent: scheme, host and port (as
    :func:`origin`), path (a trailing ``/`` ignored, an empty path is ``/``) and query. Any
    change of these is a change of address (owner decision of 11 Dec: the secrets must be
    entered again)."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/") or "/"
    return (*origin(url), path, parts.query)


def template_placeholders(template: str) -> set[str]:
    return set(_PLACEHOLDER.findall(template))


def render_body(template: str, body_format: str, values: dict[str, str]) -> bytes:
    """Replace the placeholders, escaped for the body format (JSON string content, URL
    encoding, or as is)."""

    def value(match: re.Match[str]) -> str:
        raw = values.get(match.group(1), "")
        if body_format == "json":
            return json.dumps(raw, ensure_ascii=False)[1:-1]
        if body_format == "form":
            return quote(raw, safe="")
        return raw

    return _PLACEHOLDER.sub(value, template).encode("utf-8")


def validate_telegram(cfg: TelegramConfig) -> TelegramConfig:
    if not _TOKEN.match(cfg.token):
        raise ChannelError("the bot token is not valid", code="channel_invalid")
    if not _CHAT.match(cfg.chat_id):
        raise ChannelError("the chat ID is not valid", code="channel_invalid")
    check_url(cfg.api_url, query=False)
    cfg.api_url = cfg.api_url.rstrip("/")
    return cfg


def validate_webhook(cfg: WebhookConfig) -> WebhookConfig:
    check_url(cfg.url)
    if len(cfg.headers) > MAX_HEADERS:
        raise ChannelError("too many headers", code="channel_invalid")
    seen: set[str] = set()
    for header in cfg.headers:
        lowered = header.name.lower()
        if not _HEADER_NAME.match(header.name) or lowered in _RESERVED_HEADERS:
            raise ChannelError("a header name is not valid", code="channel_invalid")
        if lowered in seen:
            raise ChannelError("a header appears twice", code="channel_invalid")
        seen.add(lowered)
        if len(header.value) > 1024 or any(ch in header.value for ch in "\r\n\0"):
            raise ChannelError("a header value is not valid", code="channel_invalid")
    if cfg.hmac_secret is not None and not 16 <= len(cfg.hmac_secret) <= 256:
        raise ChannelError(
            "the signing secret must be 16 to 256 characters", code="channel_invalid"
        )
    if len(cfg.body_template) > MAX_TEMPLATE:
        raise ChannelError("the body template is too long", code="channel_invalid")
    if cfg.method == "GET":
        return cfg
    if template_placeholders(cfg.body_template) - set(PLACEHOLDERS):
        raise ChannelError(
            "the body template uses an unknown placeholder", code="placeholder_unknown"
        )
    if cfg.body_format == "json":
        sample = {name: 'sample "value" \\ with\nlines' for name in PLACEHOLDERS}
        try:
            json.loads(render_body(cfg.body_template, "json", sample))
        except ValueError:
            raise ChannelError(
                "the body template does not give valid JSON", code="body_invalid"
            ) from None
    return cfg


def validate_email(cfg: EmailConfig) -> EmailConfig:
    if not _MAIL_HOST.match(cfg.host) or not 1 <= cfg.port <= 65535:
        raise ChannelError("the mail server is not valid", code="channel_invalid")
    if not 1 <= len(cfg.recipients) <= MAX_RECIPIENTS:
        raise ChannelError("1 to 20 recipients are needed", code="channel_invalid")
    if any(not _ADDRESS.match(a) for a in (cfg.sender, *cfg.recipients)):
        raise ChannelError("an email address is not valid", code="address_invalid")
    if len({a.lower() for a in cfg.recipients}) != len(cfg.recipients):
        raise ChannelError("a recipient appears twice", code="channel_invalid")
    if cfg.username is None:
        cfg.password = None
        return cfg
    if cfg.security == "none":
        raise ChannelError("a password needs an encrypted connection", code="password_in_clear")
    if not cfg.password:
        raise ChannelError("the password is missing", code="secret_missing")
    # smtplib signs in with ASCII only.
    if any(not (v.isascii() and v.isprintable()) for v in (cfg.username, cfg.password)):
        raise ChannelError("the user name or password is not valid", code="channel_invalid")
    return cfg


def validate(kind: ChannelKind, cfg: Config) -> Config:
    if kind == ChannelKind.TELEGRAM:
        assert isinstance(cfg, TelegramConfig)
        return validate_telegram(cfg)
    if kind == ChannelKind.EMAIL:
        assert isinstance(cfg, EmailConfig)
        return validate_email(cfg)
    assert isinstance(cfg, WebhookConfig)
    return validate_webhook(cfg)


def summary(cfg: Config) -> dict[str, Any]:
    if isinstance(cfg, TelegramConfig):
        return {"chat_id": cfg.chat_id, "api_url": cfg.api_url, "token_set": True}
    if isinstance(cfg, EmailConfig):
        return {
            "host": cfg.host,
            "port": cfg.port,
            "security": cfg.security,
            "username": cfg.username,
            "password_set": cfg.password is not None,
            "sender": cfg.sender,
            "recipients": cfg.recipients,
        }
    return {
        "url_hint": url_hint(cfg.url),
        "method": cfg.method,
        "headers": [h.name for h in cfg.headers],
        "body_format": cfg.body_format,
        "body_template": cfg.body_template,
        "hmac_set": cfg.hmac_secret is not None,
    }


def seal(key: bytes, row: AlertChannel, cfg: Config) -> None:
    """Store ``cfg`` sealed in ``row.config`` and its shown values in ``row.summary``."""
    crypto.seal(key, row, "config", cfg.model_dump_json().encode("utf-8"))
    row.summary = summary(cfg)


def unseal(key: bytes, row: AlertChannel) -> Config:
    """The stored parameters; raises :class:`ChannelError` (``decrypt_failed``)."""
    try:
        raw = crypto.unseal(key, row, "config")
        models: dict[str, type[Config]] = {
            ChannelKind.TELEGRAM.value: TelegramConfig,
            ChannelKind.WEBHOOK.value: WebhookConfig,
            ChannelKind.EMAIL.value: EmailConfig,
        }
        model = models[row.kind]
        return model.model_validate_json(raw)
    except (crypto.DecryptionError, ValidationError):
        raise ChannelError(
            "the stored channel settings cannot be read", code="decrypt_failed", status=409
        ) from None
