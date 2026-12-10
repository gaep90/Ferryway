"""Stand-in for the central's data-permission endpoint (stage 0 only).
Allows a request when the client cert CN maps to the repository prefix of the
path and the CN is not listed in /state/revoked. Counts calls in /state/calls."""
import http.server, os

ALLOWED = {"node-a": "/stack-a/", "node-b": "/stack-b/"}

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        cn = self.headers.get("X-Client-CN", "").removeprefix("CN=")
        uri = self.headers.get("X-Original-URI", "")
        method = self.headers.get("X-Original-Method", "")
        with open("/state/calls", "a") as f:
            f.write(f"{cn} {method} {uri}\n")
        revoked = open("/state/revoked").read().split() if os.path.exists("/state/revoked") else []
        readonly = open("/state/readonly").read().split() if os.path.exists("/state/readonly") else []
        ok = cn in ALLOWED and cn not in revoked and uri.startswith(ALLOWED[cn])
        if cn in readonly and method not in ("GET", "HEAD"):
            ok = False
        self.send_response(204 if ok else 403)
        self.end_headers()
    def log_message(self, *a):
        pass

http.server.ThreadingHTTPServer(("", 9000), H).serve_forever()
