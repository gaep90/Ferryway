"""A local HTTP server for notification tests: records every request and answers with queued
responses. It plays a webhook receiver and a Telegram Bot API server (``/bot<token>/sendMessage``
answers like the Bot API: ``{"ok": true, ...}``, or ``{"ok": false, ...}`` with 401 for an
unknown token). Runs on 127.0.0.1 in a thread; no real Telegram is ever contacted."""

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Received:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeReceiver:
    url: str = ""
    requests: list[Received] = field(default_factory=list)
    replies: list[Reply] = field(default_factory=list)
    """Answers to the next requests, in order; afterwards the default answer."""
    telegram_token: str | None = None

    def reply(self, *replies: Reply) -> None:
        self.replies.extend(replies)

    def _answer(self, req: Received) -> Reply:
        if self.replies:
            return self.replies.pop(0)
        if self.telegram_token is not None and req.path.endswith("/sendMessage"):
            if req.path != f"/bot{self.telegram_token}/sendMessage":
                return Reply(401, b'{"ok": false, "error_code": 401, "description": "x"}')
            return Reply(200, b'{"ok": true, "result": {"message_id": 1}}')
        return Reply(204)


@contextmanager
def fake_receiver(telegram_token: str | None = None) -> Iterator[FakeReceiver]:
    state = FakeReceiver(telegram_token=telegram_token)
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            req = Received(self.command, self.path, dict(self.headers.items()), body)
            with lock:
                state.requests.append(req)
                answer = state._answer(req)
            self.send_response(answer.status)
            for name, value in answer.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(answer.body)))
            self.end_headers()
            self.wfile.write(answer.body)

        do_GET = do_POST = do_PUT = do_PATCH = _handle

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    # Short poll: ``shutdown`` waits for it, blocking the test's event loop meanwhile.
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
