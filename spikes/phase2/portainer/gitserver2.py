"""Git over HTTP for sequences.py: port 80 open, port 81 with a password (from the environment)."""

import base64
import http.server
import os
import threading

WANT = "Basic " + base64.b64encode(os.environ["GIT_LAB_LOGIN"].encode()).decode()
os.chdir("/srv")


class Open(http.server.CGIHTTPRequestHandler):
    protocol_version = "HTTP/1.0"


class Locked(Open):
    def run_cgi(self):
        if self.headers.get("Authorization") != WANT:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="lab"')
            self.end_headers()
            return
        super().run_cgi()


threading.Thread(
    target=http.server.ThreadingHTTPServer(("", 81), Locked).serve_forever, daemon=True
).start()
http.server.ThreadingHTTPServer(("", 80), Open).serve_forever()
