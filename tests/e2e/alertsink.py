"""Alert deliveries for P17 ("no password and no definition in logs, alerts and API answers").

A small HTTP listener in the runner, on the test network, stands for both outbound channels of
the central: a webhook channel (JSON body, an invented HMAC secret and an invented header value)
and a Telegram channel whose Bot API address is this listener (an invented bot token, which by
design is part of the request path). Both channels take every event from ``info`` up. They are
created before the rounds, so every alert of the run is delivered here. They come back with
the catalog after the recovery (P15): ``after_restore`` tests both again (their secrets read
back from the catalog) and ``wait_real`` waits for a real alert after it (the recovery hold's).

``check`` (called by ``backup.check_leaks``) requires the two channel tests (positive control),
on a full run at least one real alert per channel, and both tests again after a recovery; then
it scans every delivered body for the planted secrets: repository and catalog passwords, node
keys, the SFTP password, ping addresses, the Portainer key, the master key and both definition
canaries.
"""

import json
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

from fwe2e import log, wait_for
from stage4 import check_no_leak

if TYPE_CHECKING:
    from backup import Ctx

SINK_PORT = 8098
CHAT_ID = "-1001234567890"  # invented
TELEGRAM_OK = json.dumps({"ok": True, "result": {"message_id": 1}}).encode()


@dataclass
class Delivery:
    channel: str  # "webhook" or "telegram"
    path: str
    headers: dict[str, str]  # names in lower case
    body: bytes
    at: float  # time.monotonic() at arrival

    @property
    def event(self) -> str | None:
        """The event of a webhook delivery (JSON body); None for Telegram."""
        if self.channel != "webhook":
            return None
        try:
            found = json.loads(self.body).get("event")
        except (ValueError, AttributeError):
            return None
        return str(found) if found is not None else None


class AlertSink:
    """Records every request; ``/hook`` is the webhook, ``/tg/bot<token>/sendMessage`` the Bot
    API. Answers 200 (with the Bot API's ``ok`` for Telegram)."""

    def __init__(self, address: str) -> None:
        self.address = address
        self.deliveries: list[Delivery] = []
        self.hook_header = "e2e-hdr-" + secrets.token_urlsafe(18)
        self.hmac_secret = "e2e-hmac-" + secrets.token_urlsafe(18)
        self.bot_token = "123456789:" + secrets.token_urlsafe(30)
        self.channel_ids: dict[str, str] = {}
        self.restored_at: float | None = None  # set by mark_restore
        # time.monotonic() of each channel test asked (each sends one message per channel).
        self.tests: list[float] = []
        lock = threading.Lock()
        deliveries = self.deliveries

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                channel = "telegram" if self.path.startswith("/tg/") else "webhook"
                headers = {k.lower(): v for k, v in self.headers.items()}
                with lock:
                    deliveries.append(Delivery(channel, self.path, headers, body, time.monotonic()))
                answer = TELEGRAM_OK if channel == "telegram" else b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, format: str, *args: Any) -> None:
                pass  # the Telegram path holds the bot token

        self.server = ThreadingHTTPServer((address, SINK_PORT), Handler)
        threading.Thread(target=self.server.serve_forever, name="alert-sink", daemon=True).start()

    @property
    def base(self) -> str:
        return f"http://{self.address}:{SINK_PORT}"

    def install(self, ctx: "Ctx") -> None:
        """Both channels through the API, each sent a test message. The invented secrets join
        the hidden values (never in an API answer or a log)."""
        ctx.hidden += [self.hook_header, self.hmac_secret, self.bot_token]
        common = {"enabled": True, "language": "en", "min_severity": "info"}
        webhook = ctx.api.call(
            "POST",
            "/alerts/channels",
            {
                **common,
                "kind": "webhook",
                "name": "e2e-webhook",
                "webhook": {
                    "url": f"{self.base}/hook",
                    "method": "POST",
                    "body_format": "json",
                    "headers": [{"name": "X-E2E-Token", "value": self.hook_header}],
                    "hmac_secret": self.hmac_secret,
                },
            },
        )
        telegram = ctx.api.call(
            "POST",
            "/alerts/channels",
            {
                **common,
                "kind": "telegram",
                "name": "e2e-telegram",
                "telegram": {
                    "token": self.bot_token,
                    "chat_id": CHAT_ID,
                    "api_url": f"{self.base}/tg",
                },
            },
        )
        self.channel_ids = {"webhook": webhook["id"], "telegram": telegram["id"]}
        self.test_channels(ctx)
        log("alert channels: webhook and Telegram (Bot API address on the test network) tested")

    def test_channels(self, ctx: "Ctx") -> None:
        """Each channel's test message, received with its secrets: the webhook's header value
        and HMAC signature, the bot token in the Bot API path."""
        first = len(self.deliveries)
        self.tests.append(time.monotonic())
        for kind, channel_id in self.channel_ids.items():
            result = ctx.api.call("POST", f"/alerts/channels/{channel_id}/test")
            assert result["ok"] is True, (kind, result)
        new = self.deliveries[first:]
        hook = next((d for d in new if d.event == "test"), None)
        assert hook is not None, "the webhook test did not arrive"
        assert hook.headers.get("x-e2e-token") == self.hook_header, "custom header not sent"
        assert hook.headers.get("x-ferryway-signature", "").startswith("sha256="), hook.headers
        tg = next((d for d in new if d.channel == "telegram"), None)
        assert tg is not None, "the Telegram test did not arrive"
        assert tg.path == f"/tg/bot{self.bot_token}/sendMessage", "unexpected Bot API path"
        assert json.loads(tg.body)["chat_id"] == CHAT_ID

    def mark_restore(self) -> None:
        """P15 is about to restore from the catalog: later deliveries count as after it."""
        self.restored_at = time.monotonic()

    def after_restore(self, ctx: "Ctx") -> None:
        """After P15: both channels came back with the catalog, their secrets decrypted with
        the typed master key; each is tested again."""
        assert self.restored_at is not None, "mark_restore first"
        self.test_channels(ctx)
        log("alert channels: both tested again after the restore from the catalog")

    def real(self, channel: str, since: float = 0.0) -> int:
        """Deliveries on ``channel`` since ``since`` that are not channel tests: told apart by
        the event on the webhook (JSON), by count on Telegram (plain text; each test asked
        since then sent one message)."""
        got = [d for d in self.deliveries if d.channel == channel and d.at >= since]
        if channel == "webhook":
            return sum(1 for d in got if d.event != "test")
        return len(got) - sum(1 for t in self.tests if t >= since)

    def wait_real(self, event: str, timeout: float = 120) -> None:
        """A real alert after the restore on both channels: ``event`` on the webhook (its JSON
        names the event), and one more message than the tests on Telegram."""
        assert self.restored_at is not None, "mark_restore first"
        since = self.restored_at

        def arrived() -> bool:
            hook = any(d.event == event for d in self.deliveries if d.at >= since)
            return hook and self.real("telegram", since) > 0

        wait_for(f"the {event} alert on both channels", arrived, timeout, every=1)

    def check(self, values: list[str], full_run: bool) -> None:
        kinds = ("webhook", "telegram")
        by_channel = {k: [d for d in self.deliveries if d.channel == k] for k in kinds}
        if full_run:
            for kind in kinds:
                assert self.real(kind) > 0, f"no alert to the {kind} channel besides its tests"
        if self.restored_at is not None:
            since = self.restored_at
            for kind, items in by_channel.items():
                after = [d for d in items if d.at >= since]
                assert after, f"nothing delivered to the {kind} channel after the restore"
        for i, d in enumerate(self.deliveries):
            check_no_leak(f"alert delivery {i} ({d.channel})", d.body, values)
            # Header values other than the channel's own secret and its signature.
            own = {"x-e2e-token", "x-ferryway-signature"}
            other = "\n".join(v for k, v in d.headers.items() if k not in own)
            check_no_leak(f"the headers of alert delivery {i} ({d.channel})", other, values)
        counts = ", ".join(f"{len(v)} {k}" for k, v in by_channel.items())
        log(f"alerts: no password, key, ping address or definition in {counts} deliveries")

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
