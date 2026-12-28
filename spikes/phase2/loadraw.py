"""loadraw.py <node url> <platform json>: POST the tar read from stdin to
/v1.48/images/load?quiet=1&platform=<platform>, print the HTTP status and each response line
(image IDs masked by the caller)."""
import sys
import urllib.error
import urllib.parse
import urllib.request

url = f"{sys.argv[1]}/v1.48/images/load?quiet=1&platform={urllib.parse.quote(sys.argv[2])}"
req = urllib.request.Request(url, data=sys.stdin.buffer.read(), method="POST",
                             headers={"Content-Type": "application/x-tar"})
try:
    r = urllib.request.urlopen(req)
    code, body = r.status, r.read()
except urllib.error.HTTPError as e:
    code, body = e.code, e.read()
print(code)
for line in body.decode(errors="replace").splitlines():
    print(line)
