"""The central's own NFS destinations against a real server (./dev nfs-test): runs in the central
image, with the restrictions of deploy/central/compose.yaml.

The destination test of the web form on each export; then a restic repository through the append-only
data service and through the central's own maintenance, on NFS 3 and 4 (or only the versions given).
"""

import asyncio
import hashlib
import os
import subprocess
import sys
from pathlib import Path

from ferryway_central.config import Settings as AppSettings
from ferryway_central.destinations import kinds, probe, rclone

HOST = sys.argv[1]
TMP = Path("/tmp")  # noqa: S108 - a tmpfs of its own


def settings(export: str, **ids: int) -> kinds.Settings:
    return kinds.validate("nfs", "ferryway", {"host": HOST, "export": f"/srv/{export}", **ids}, {})


async def tested(export: str, **ids: int) -> tuple[bool, str]:
    result = await probe.probe(rclone.Tools.of(AppSettings()), settings(export, **ids))
    return result.ok, " | ".join(f"{s.name}: {s.message}" for s in result.steps if not s.ok)


def run(env: dict[str, str], *args: str, ok: bool = True) -> str:
    done = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
    if (done.returncode == 0) != ok:
        raise SystemExit(f"{args[:3]}: {done.returncode} {done.stderr[-600:]}")
    return done.stdout


def digests(folder: Path) -> list[str]:
    return [hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*.bin"))]


def repository(version: str) -> None:
    s = settings("open")
    env = {**rclone.base_env(), **kinds.rclone_env(s), "FERRYWAY_NFS_VERSION": version}
    env |= {"RESTIC_PASSWORD": "test-only", "RESTIC_CACHE_DIR": f"/tmp/cache{version}"}
    env["RCLONE_CONFIG"] = "notfound"
    data = TMP / f"data{version}"
    for i in range(120):
        file = data / str(i % 7) / f"{i}.bin"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(os.urandom(3_000_000 if i < 8 else 5_000))
    folder = f"{kinds.remote_repos(s)}/v{version}"
    sock = f"/tmp/s{version}.sock"
    serve = subprocess.Popen(
        ["rclone", "serve", "restic", "--append-only", "--addr", f"unix://{sock}", folder],
        env=env, stderr=(TMP / f"serve{version}.log").open("w"),
    )  # fmt: skip
    try:
        while not os.path.exists(sock):
            assert serve.poll() is None, "the data service ended"
        node = ["restic", "-r", f"rest:http+unix://{sock}:/"]
        run(env, *node, "init")
        run(env, *node, "backup", str(data))
        run(env, *node, "backup", str(data))
        run(env, *node, "forget", "--keep-last", "1", ok=False)  # nodes cannot delete
    except SystemExit:
        lines = (TMP / f"serve{version}.log").read_text().splitlines()
        print("data service:", *lines[:12], sep="\n  ")
        raise
    finally:
        serve.terminate()
        serve.wait()
    central = ["restic", "-r", f"rclone:{folder}"]
    run(env, *central, "forget", "--keep-last", "1", "--prune")
    run(env, *central, "check", "--read-data")
    target = TMP / f"back{version}"
    run(env, *central, "restore", "latest", "--target", str(target))
    assert digests(target) == digests(data), "the restored files differ"
    run(env, "rclone", "purge", folder)
    print(f"NFS {version}: backup, no deletion from nodes, prune, full check, restore: equal")


async def main() -> None:
    for export, ids, good in (
        ("open", {}, True),
        ("secure", {}, True),
        ("squash", {}, True),
        ("other", {}, False),
        ("other", {"uid": 1500, "gid": 1500}, True),
        ("ro", {}, False),
        ("denied", {}, False),
        ("nothing", {}, False),
    ):
        ok, why = await tested(export, **ids)
        print(f"{export} {ids or ''}: {'works' if ok else 'refused, ' + why}")
        assert ok == good and (ok or why), export


if len(sys.argv) < 3:
    asyncio.run(main())
for v in sys.argv[2:] or ("3", "4"):
    repository(v)
