"""Sending one message by email (SMTP, ``smtplib`` in a thread; phase 3).

The certificate is always verified; ``starttls`` never falls back to clear text. Failures are
fixed codes: the server's own text may repeat addresses and is never stored or logged.
Design: docs/dev/phase3-email-design.md.
"""

import asyncio
import contextlib
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

from ferryway_central.clock import utcnow
from ferryway_central.notify.channels import EmailConfig

MAX_SUBJECT = 200


class _Attempt:
    """The connection of one attempt, closed from outside when the deadline passes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client: smtplib.SMTP | None = None
        self._over = False

    def hold(self, client: smtplib.SMTP) -> None:
        with self._lock:
            self._client = client
            over = self._over
        if over:
            client.close()
            raise TimeoutError

    def abort(self) -> None:
        with self._lock:
            self._over = True
            client = self._client
        if client is not None:
            client.close()


def compose(cfg: EmailConfig, text: str) -> EmailMessage:
    first = text.splitlines()[0] if text.strip() else ""
    subject = "".join(ch for ch in first if ch.isprintable())[:MAX_SUBJECT]
    mail = EmailMessage()
    mail["Subject"] = f"[Ferryway] {subject}".rstrip()
    mail["From"] = cfg.sender
    mail["To"] = ", ".join(cfg.recipients)
    mail["Date"] = format_datetime(utcnow())
    mail["Message-ID"] = make_msgid(domain=_domain(cfg))
    mail["Auto-Submitted"] = "auto-generated"
    mail.set_content(text)
    return mail


def _domain(cfg: EmailConfig) -> str:
    return cfg.sender.rpartition("@")[2]


def _deliver(
    cfg: EmailConfig, mail: EmailMessage, timeout: float, context: ssl.SSLContext, attempt: _Attempt
) -> str | None:
    """None when the server took the message, else ``smtp_recipient``: some were refused."""
    name = _domain(cfg)
    client: smtplib.SMTP
    if cfg.security == "tls":
        client = smtplib.SMTP_SSL(cfg.host, cfg.port, name, timeout=timeout, context=context)
    else:
        client = smtplib.SMTP(cfg.host, cfg.port, name, timeout=timeout)
    try:
        attempt.hold(client)
        if cfg.security == "starttls":
            client.ehlo()
            if not client.has_extn("starttls"):
                return "smtp_no_tls"
            client.starttls(context=context)
        if cfg.username is not None and cfg.password is not None:
            try:
                client.login(cfg.username, cfg.password)
            except smtplib.SMTPNotSupportedError:
                return "smtp_auth"
        refused = client.send_message(mail, cfg.sender, cfg.recipients)
        with contextlib.suppress(OSError):  # SMTPException is one: the message was taken
            client.quit()
        return "smtp_recipient_some" if refused else None
    finally:
        client.close()


def error_code(err: BaseException) -> str:
    cause: BaseException | None = err
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return "tls"
        if isinstance(cause, TimeoutError):
            return "timeout"
        cause = cause.__cause__ or cause.__context__
    if isinstance(err, smtplib.SMTPAuthenticationError):
        return "smtp_auth"
    if isinstance(err, smtplib.SMTPRecipientsRefused):
        return "smtp_recipient"
    if isinstance(err, smtplib.SMTPSenderRefused):
        return "smtp_sender"
    if isinstance(err, smtplib.SMTPConnectError | smtplib.SMTPServerDisconnected):
        return "unreachable"
    if isinstance(err, smtplib.SMTPException):
        return "smtp_refused"
    if isinstance(err, OSError):
        return "unreachable"
    return "other"


async def send(
    cfg: EmailConfig,
    text: str,
    *,
    every_recipient: bool,
    timeout: float,
    deadline: float,
    context: ssl.SSLContext | None = None,
) -> str | None:
    """Send ``text``; the error code, or None when the server took the message."""
    attempt = _Attempt()
    try:
        ssl_context = context or ssl.create_default_context()
        async with asyncio.timeout(deadline):
            found = await asyncio.to_thread(
                _deliver, cfg, compose(cfg, text), timeout, ssl_context, attempt
            )
    except Exception as err:  # every failure becomes a fixed code
        return error_code(err)
    finally:
        attempt.abort()
    if found == "smtp_recipient_some":
        return "smtp_recipient" if every_recipient else None
    return found
