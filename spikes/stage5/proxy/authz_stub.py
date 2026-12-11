"""Stand-in for the central's data-permission endpoint (stage 5 checks only).

Caddy's forward_auth calls GET /authz for every agent request under /repo/. The stub allows
the request (204) only when all of these hold, else 403:
  - the shared proxy secret is present (the request comes from Caddy),
  - the client certificate fingerprint has a grant in /state/grants.json, i.e. an operation
    "in progress" for that node on exactly that destination and repository,
  - the original URI is a well-formed restic REST path inside /repo/<dest>/<repo>/,
    with no query string, no "..", no "//", no percent-encoding,
  - the method fits the grant: backup = GET, HEAD, POST, DELETE on locks/ only;
    restore = GET, HEAD only.
Each decision is appended to /state/calls ("<allow|deny> <reason> <method> <uri>").
grants.json: [{"fp": "<sha256 hex>", "dest": "<uuid>", "repo": "<uuid>", "mode": "backup"}]
"""

import http.server
import json
import re

SECRET_FILE = "/state/proxy.secret"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ID = r"[0-9a-f]{64}"
PATH = re.compile(
    rf"^/repo/(?P<dest>{UUID})/(?P<repo>{UUID})/"
    rf"(?P<rest>config|(?P<type>data|keys|locks|snapshots|index)/(?P<name>{ID})?)$"
)
METHODS = {"backup": {"GET", "HEAD", "POST", "DELETE"}, "restore": {"GET", "HEAD"}}


def decide(headers) -> tuple[bool, str]:
    try:
        secret = open(SECRET_FILE).read().strip()
    except OSError:
        return False, "no-secret-file"
    if headers.get("X-Ferryway-Proxy-Auth", "") != secret:
        return False, "proxy-secret"
    fp = headers.get("X-Ferryway-Client-Fingerprint", "").lower()
    method = headers.get("X-Ferryway-Original-Method", "")
    uri = headers.get("X-Ferryway-Original-Uri", "")
    if "?" in uri or "%" in uri:
        return False, "query-or-encoding"
    m = PATH.match(uri)
    if not m:
        return False, "path-shape"
    try:
        grants = json.load(open("/state/grants.json"))
    except (OSError, ValueError):
        grants = []
    grant = next(
        (g for g in grants if g["fp"] == fp and g["dest"] == m["dest"] and g["repo"] == m["repo"]),
        None,
    )
    if grant is None:
        return False, "no-operation"
    if method not in METHODS[grant["mode"]]:
        return False, "method-" + grant["mode"]
    if method == "DELETE" and m["type"] != "locks":
        return False, "delete-not-lock"
    if method == "POST" and (m["rest"] == "config" or m["name"] is None):
        return False, "post-shape"
    return True, grant["mode"]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        ok, why = decide(self.headers)
        with open("/state/calls", "a") as f:
            f.write(
                f"{'allow' if ok else 'deny'} {why} {self.headers.get('X-Ferryway-Original-Method', '')} "
                f"{self.headers.get('X-Ferryway-Original-Uri', '')}\n"
            )
        self.send_response(204 if ok else 403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


http.server.ThreadingHTTPServer(("", 9000), Handler).serve_forever()
