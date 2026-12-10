# ruff: noqa: E501 - the fakes are program text embedded in strings
"""Fake ``rclone`` and ``restic`` programs for stage 5 unit tests (the real ones are used by
``./dev py-test-data``).

Both are small Python scripts written into a test directory. They behave like the real tools
for the commands Ferryway runs, on local folders only, and append one JSON line per call to a
log (argv and the *names* of the ``RCLONE_*`` / ``RESTIC_*`` variables, never values).

Failure modes, chosen by invented values:

- an ``smb``/``sftp``/``ftp`` password revealing to :data:`WRONG_PASSWORD`: rclone fails with an
  error line that repeats the password (clear and obscured), to test redaction;
- ``sftp``: the presented host key is :data:`HOST_KEY`; any other pinned key fails with
  "host key mismatch";
- ``ftp`` and ``s3``: ``about`` is not supported;
- restic: a ``LOCKED`` file in the repository folder makes every command exit 11.
"""

import base64
import struct
import sys
from pathlib import Path

WRONG_PASSWORD = "wrong-pass-example-1"  # noqa: S105 - fake test value
_BLOB = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes(range(32))
HOST_KEY = "ssh-ed25519 " + base64.b64encode(_BLOB).decode()

_COMMON = r"""
import base64, hashlib, json, os, shutil, signal, socket, sys
from pathlib import Path
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

LOG = {log!r}
REMOTES = {remotes!r}
HOST_KEY = {host_key!r}
WRONG = {wrong!r}
KEY = bytes.fromhex("9c935b48730a554d6bfd7c63c886a92bd390198eb8128afbf4de162b8b95f638")

def reveal(v):
    raw = base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
    d = Cipher(algorithms.AES(KEY), modes.CTR(raw[:16])).decryptor()
    return (d.update(raw[16:]) + d.finalize()).decode()

def log(tool, argv):
    names = sorted(k for k in os.environ if k.startswith(("RCLONE_", "RESTIC_")))
    with open(LOG, "a") as f:
        f.write(json.dumps({{"tool": tool, "argv": argv, "env": names,
                             "other_env": sorted(k for k in os.environ
                                                 if not k.startswith(("RCLONE_", "RESTIC_")))}}) + "\n")

def cfg(key, conf=None):
    if conf is not None:
        return conf.get(key.lower())
    return os.environ.get("RCLONE_CONFIG_DEST_" + key)

def fail(msg, code=1):
    sys.stderr.write("2026/12/10 10:00:00 ERROR : " + msg + "\n")
    sys.exit(code)

def check_login(conf=None):
    kind = cfg("TYPE", conf)
    if kind in ("smb", "sftp", "ftp"):
        obscured = cfg("PASS", conf)
        if obscured:
            try:
                clear = reveal(obscured)
            except Exception:
                fail("input too short when revealing password - is it obscured?")
            if clear == WRONG:
                fail("couldn't connect: login refused for user %s (password %s, obscured %s)"
                     % (cfg("USER", conf), clear, obscured))
        elif not cfg("KEY_PEM", conf):
            fail("no password")
    if kind == "sftp" and conf is None and cfg("HOST_KEYS") != HOST_KEY:
        fail("ssh: handshake failed: host key mismatch")

def local_path(remote, conf=None):
    assert remote.startswith("DEST:"), remote
    path = remote[5:]
    kind = cfg("TYPE", conf)
    if kind == "local":
        return Path(path)
    host = cfg("HOST", conf) or "s3"
    return Path(REMOTES) / kind / host / path.lstrip("/")
"""

RCLONE = (
    "#!{python}\n"
    + _COMMON
    + r"""
WITH_VALUE = {{"--config", "--low-level-retries", "--retries", "--contimeout", "--timeout",
               "--addr"}}
argv = sys.argv[1:]
log("rclone", argv)
opts, pos, i = {{}}, [], 0
while i < len(argv):
    a = argv[i]
    if a in WITH_VALUE:
        opts[a] = argv[i + 1]; i += 2; continue
    if a.startswith("-"):
        opts[a] = True; i += 1; continue
    pos.append(a); i += 1

if pos == ["version"]:
    print("rclone v1.76.1-fake"); sys.exit(0)

conf = None
if opts.get("--config"):
    conf = {{}}
    for line in Path(opts["--config"]).read_text().splitlines():
        k, _, v = line.partition("=")
        if v:
            conf[k.strip()] = v.strip()
    assert os.stat(opts["--config"]).st_mode & 0o077 == 0, "pin config readable by others"
    check_login(conf)
    if "--sftp-pin-host-key" in opts:
        with open(opts["--config"], "a") as f:
            f.write("host_keys = " + HOST_KEY + "\n")
    print("upload/")
    sys.exit(0)

check_login()
cmd, args = pos[0], pos[1:]
if cmd == "lsf":
    p = local_path(args[0])
    if not p.is_dir():
        fail("error listing: directory not found", 3)
    for e in sorted(p.iterdir()):
        print(e.name + ("/" if e.is_dir() else ""))
elif cmd == "rcat":
    p = local_path(args[0]); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(sys.stdin.buffer.read())
elif cmd == "cat":
    p = local_path(args[0])
    if not p.is_file():
        fail("object not found", 3)
    sys.stdout.buffer.write(p.read_bytes())
elif cmd == "deletefile":
    local_path(args[0]).unlink()
elif cmd == "about":
    if cfg("TYPE") in ("ftp", "s3"):
        fail("about: " + cfg("TYPE") + " doesn't support about")
    u = shutil.disk_usage(local_path(args[0]))
    print(json.dumps({{"total": u.total, "used": u.used, "free": u.free}}))
elif pos[:2] == ["serve", "restic"]:
    assert "--append-only" in opts, "serve without --append-only"
    path = opts["--addr"][len("unix://"):]
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.bind(path)
    except OSError:
        fail("bind: address already in use")
    s.listen(8)
    def stop(*_):
        os.unlink(path); sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    sys.stderr.write(json.dumps({{"level": "info", "msg": "Serving restic REST API on " + path}}) + "\n")
    sys.stderr.flush()
    while True:
        c, _ = s.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        c.close()
else:
    fail("unknown command " + cmd, 2)
"""
)

RESTIC = (
    "#!{python}\n"
    + _COMMON
    + r"""
argv = sys.argv[1:]
log("restic", argv)
if argv == ["version"]:
    print("restic 0.20.0-fake"); sys.exit(0)
assert os.environ.get("RCLONE_CONFIG") == "notfound", "RCLONE_CONFIG not set"
assert os.environ.get("RESTIC_PASSWORD"), "no password"
i, repo, rest = 0, None, []
while i < len(argv):
    if argv[i] in ("-o", "-r"):
        if argv[i] == "-r":
            repo = argv[i + 1]
        i += 2; continue
    rest.append(argv[i]); i += 1
rest = [a for a in rest if a != "--no-lock"]
check_login()
d = local_path(repo[len("rclone:"):])
conf = d / "config"
pw = hashlib.sha256(os.environ["RESTIC_PASSWORD"].encode()).hexdigest()
if (d / "LOCKED").exists():
    sys.stderr.write("repo already locked\n"); sys.exit(11)
if rest[0] == "init":
    if conf.exists():
        sys.stderr.write("Fatal: create repository failed: config file already exists\n"); sys.exit(1)
    d.mkdir(parents=True)
    conf.write_text(json.dumps({{"version": 2, "id": "ab" * 32, "chunker_polynomial": "3dea92648f6e83", "pw": pw}}))
    print("created restic repository abab at " + repo); sys.exit(0)
if not conf.exists():
    sys.stderr.write("Fatal: repository does not exist: unable to open config file\n"); sys.exit(10)
data = json.loads(conf.read_text())
if data["pw"] != pw:
    sys.stderr.write("Fatal: wrong password or no key found\n"); sys.exit(12)
if rest[:2] == ["cat", "config"]:
    print(json.dumps({{k: v for k, v in data.items() if k != "pw"}}))
elif rest[0] == "snapshots":
    print("[]")
elif rest[0] in ("forget", "prune", "check", "unlock"):
    print("no errors were found")
else:
    sys.stderr.write("unknown\n"); sys.exit(2)
"""
)


def install(directory: Path) -> tuple[Path, Path, Path]:
    """Write the fakes; returns (rclone, restic, log file)."""
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "calls.jsonl"
    log.touch()
    remotes = directory / "remotes"
    values = {
        "python": sys.executable,
        "log": str(log),
        "remotes": str(remotes),
        "host_key": HOST_KEY,
        "wrong": WRONG_PASSWORD,
    }
    out = []
    for name, template in (("rclone", RCLONE), ("restic", RESTIC)):
        path = directory / name
        path.write_text(template.format(**values))
        path.chmod(0o755)
        out.append(path)
    return out[0], out[1], log
