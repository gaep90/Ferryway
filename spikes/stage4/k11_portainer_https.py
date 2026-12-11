"""K11: Portainer over HTTPS with its self-signed certificate (Q5 of the stage 4 design).
Usage: python3 k11_portainer_https.py <init|probe> <host> <out prefix>
init: create the admin over HTTPS (SETUP_TOKEN in env), read the SSL settings and check HTTP.
probe: fetch the certificate, try the ways a client can trust it, compare with the last probe.
Runs in the central's runtime image (python:3.13-slim, stdlib ssl). Invented values only."""
import hashlib, json, os, socket, ssl, sys, time, urllib.request, urllib.error

MODE, HOST, OUT = sys.argv[1:4]
HTTPS, HTTP = f"https://{HOST}:9443", f"http://{HOST}:9000"
ADMIN_PW = "test-only-admin-pw-123"
FAILED = 0
NOVERIFY = ssl.create_default_context(); NOVERIFY.check_hostname = False; NOVERIFY.verify_mode = ssl.CERT_NONE


def check(ok, msg):
    global FAILED
    print(("PASS: " if ok else "FAIL: ") + msg)
    FAILED |= 0 if ok else 1


def call(method, url, body=None, headers=None, ctx=NOVERIFY):
    h = dict(headers or {}); data = None
    if body is not None:
        data = json.dumps(body).encode(); h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx if url.startswith("https") else None) as r:
            b = r.read()
            try: return r.status, json.loads(b)
            except ValueError: return r.status, b
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:200]


def handshake(ctx, name):
    try:
        with socket.create_connection((HOST, 9443), timeout=10) as s:
            with ctx.wrap_socket(s, server_hostname=name) as t:
                return "ok", t.getpeercert(binary_form=True)
    except ssl.SSLCertVerificationError as e:
        return f"refused: {e.verify_message}", None
    except Exception as e:
        return f"error: {type(e).__name__}: {e}", None


for _ in range(90):
    try:
        if call("GET", HTTPS + "/api/status")[0] == 200: break
    except Exception: pass
    time.sleep(1)

if MODE == "init":
    st, ver = call("GET", HTTPS + "/api/status"); print("portainer", ver.get("Version"))
    setup = {"X-Setup-Token": os.environ["SETUP_TOKEN"]} if os.environ.get("SETUP_TOKEN") else {}
    st, _ = call("POST", HTTPS + "/api/users/admin/init", {"Username": "admin", "Password": ADMIN_PW}, setup)
    check(st == 200, f"admin init over HTTPS ({st})")
    jwt = call("POST", HTTPS + "/api/auth", {"Username": "admin", "Password": ADMIN_PW})[1]["jwt"]
    K = {"X-API-Key": call("POST", HTTPS + "/api/users/1/tokens", {"password": ADMIN_PW, "description": "fw-s4-test"},
                           {"Authorization": "Bearer " + jwt})[1]["rawAPIKey"]}
    st, sslset = call("GET", HTTPS + "/api/ssl", headers=K)
    print(f"  GET /api/ssl: HTTP {st} {json.dumps(sslset, sort_keys=True) if st == 200 else ''}")
    try:
        st, _ = call("GET", HTTP + "/api/status")
        print(f"  plain HTTP on 9000 while HTTPS is on: HTTP {st}")
    except Exception as e:
        print(f"  plain HTTP on 9000: {type(e).__name__}")
    sys.exit(FAILED)

# probe
pem = ssl.get_server_certificate((HOST, 9443))
der = ssl.PEM_cert_to_DER_cert(pem)
fp = hashlib.sha256(der).hexdigest()
open(OUT + "-cert.pem", "w").write(pem)
info = ssl._ssl._test_decode_cert(OUT + "-cert.pem")   # stdlib decoder, used by the ssl test suite
print(f"  certificate: subject={info.get('subject')} issuer={info.get('issuer')} "
      f"SAN={info.get('subjectAltName', 'none')} notBefore={info.get('notBefore')} notAfter={info.get('notAfter')}")
prev = OUT + "-fp.txt"
if os.path.exists(prev):
    print(f"  same certificate as the previous probe: {open(prev).read().strip() == fp}")
open(prev, "w").write(fp + "\n")
pin = OUT + "-pin.pem"          # the certificate trusted at the first probe ("pinned")
if not os.path.exists(pin):
    open(pin, "w").write(pem)
same_as_pin = open(pin).read() == pem
print(f"  Python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}; default verify_flags strict={bool(ssl.create_default_context().verify_flags & ssl.VERIFY_X509_STRICT)}")
def ctx_for(cafile, hostname_check):
    c = ssl.create_default_context(cafile=cafile); c.check_hostname = hostname_check; return c
modes = [("presented cert as only CA, hostname check on", lambda: ctx_for(OUT + "-cert.pem", True)),
         ("presented cert as only CA, hostname check off", lambda: ctx_for(OUT + "-cert.pem", False)),
         ("pinned cert (first probe) as only CA, hostname check off", lambda: ctx_for(pin, False))]
if os.environ.get("CA_FILE"):
    modes.append(("own CA as cafile, hostname check on", lambda: ctx_for(os.environ["CA_FILE"], True)))
for label, mk in modes:
    print(f"  {label}: by container name: {handshake(mk(), HOST)[0]}; as localhost: {handshake(mk(), 'localhost')[0]}")
r = handshake(ctx_for(pin, False), HOST)[0]
check((r == "ok") == same_as_pin, f"pinned certificate as the only trust anchor (hostname check off): {r}; presented cert is the pinned one: {same_as_pin}")
if os.environ.get("CA_FILE"):
    r = handshake(ctx_for(os.environ["CA_FILE"], True), HOST)[0]
    check(r == "ok", f"own CA given as cafile, default context, by name: {r}")
res, got = handshake(NOVERIFY, HOST)
check(res == "ok" and (hashlib.sha256(got).hexdigest() == fp), "fingerprint of the certificate seen in a handshake equals the fetched one")
sys.exit(FAILED)
