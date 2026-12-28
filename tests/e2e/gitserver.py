"""A small Git server for the Git stacks of the migration test: ``git http-backend`` behind a
login, in the runner, on the test network. Portainer clones from it, and polls it.

The login is generated per run. ``schemes`` holds how each request signed in (``Basic``,
``Bearer``): on Portainer 2.39 the kind of login is a field of the stack that a rewrite of the
stack's Git settings would lose."""

import base64
import os
import secrets
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GIT_PORT = 8097
GIT_USER = "deploy-example"


class GitServer:
    def __init__(self, address: str) -> None:
        self.address = address
        self.password = "e2e-git-" + secrets.token_urlsafe(18)
        self.schemes: list[str] = []
        self.refused = 0  # requests without the login (a client may ask once without)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        server = self
        basic = base64.b64encode(f"{GIT_USER}:{self.password}".encode()).decode()
        logins = {f"Basic {basic}": "Basic", f"Bearer {self.password}": "Bearer"}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _serve(self) -> None:
                scheme = logins.get(self.headers.get("Authorization") or "")
                body = self._body()
                if scheme is None:
                    server.refused += 1
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="fw-e2e"')
                    self.end_headers()
                    return
                server.schemes.append(scheme)
                path, _, query = self.path.partition("?")
                cgi = {
                    "PATH": os.environ["PATH"],
                    "GIT_PROJECT_ROOT": str(server.root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": path,
                    "QUERY_STRING": query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type") or "",
                    "CONTENT_LENGTH": str(len(body)),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding") or "",
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol") or "",
                }
                out = subprocess.run(
                    ["git", "http-backend"],  # noqa: S607
                    input=body, env=cgi, capture_output=True, check=False,
                ).stdout  # fmt: skip
                head, _, content = out.partition(b"\r\n\r\n")
                headers = [h.split(": ", 1) for h in head.decode().split("\r\n") if ": " in h]
                status = next((int(v.split()[0]) for k, v in headers if k == "Status"), 200)
                self.send_response(status)
                for name, value in headers:
                    if name != "Status":
                        self.send_header(name, value)
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST = _serve

            def _body(self) -> bytes:
                if (self.headers.get("Transfer-Encoding") or "").lower() != "chunked":
                    return self.rfile.read(int(self.headers.get("Content-Length") or 0))
                parts = []
                while size := int(self.rfile.readline().split(b";")[0], 16):
                    parts.append(self.rfile.read(size))
                    self.rfile.readline()
                self.rfile.readline()
                return b"".join(parts)

            def log_message(self, *_args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer((address, GIT_PORT), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True, name="git").start()

    def url(self, repo: str) -> str:
        return f"http://{self.address}:{GIT_PORT}/{repo}.git"

    def commit(self, repo: str, files: dict[str, str], message: str) -> None:
        """Put ``files`` on ``main``; makes the repository the first time."""
        bare, work = self.root / f"{repo}.git", self.root / "work" / repo
        if not bare.exists():
            self._git("init", "-q", "--bare", "-b", "main", str(bare))
            self._git("init", "-q", "-b", "main", str(work))
            self._git("-C", str(work), "remote", "add", "origin", str(bare))
        for path, content in files.items():
            target = work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self._git("-C", str(work), "add", "-A")
        self._git(
            "-C", str(work), "-c", "user.name=fw-e2e", "-c", "user.email=fw-e2e@example.test",
            "commit", "-q", "--allow-empty", "-m", message,
        )  # fmt: skip
        self._git("-C", str(work), "push", "-q", "origin", "main")

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], capture_output=True, check=True)  # noqa: S603, S607

    def close(self) -> None:
        self._httpd.shutdown()
        self._tmp.cleanup()
