"""Do calls with a valid API key fail while Portainer backs itself up? One server, no nodes.
Usage: reads.py <version>. 2.39 closes its database for the copy, 2.45 copies it open."""

import sys
import time

import lab as l
from lab import Lab, background, run, say

lab = Lab(sys.argv[1])


def reads(seconds):
    out, end = [], time.time() + seconds
    while time.time() < end:
        status, _, _ = lab.call("GET", "/api/stacks")
        out.append((time.time(), status))
    return out


def count(rows):
    return {s: sum(r[1] == s for r in rows) for s in sorted({r[1] for r in rows})}


try:
    lab.down()
    run("docker", "network", "create", lab.net)
    lab.portainer("portainer")
    l.ENGINES.clear()  # no environments
    lab.setup()
    say(f"Portainer CE {lab.version}")
    say(f"10s of reads, no backup: {count(reads(10))}")
    th, box = background(lambda: reads(10))
    spans = []
    while th.is_alive():
        start = time.time()
        lab.call("POST", "/api/backup", {"password": "invented"}, raw=True)
        spans.append((start, time.time()))
        time.sleep(0.2)
    th.join()
    bad = [r for r in box[0] if r[1] != 200]
    inside = sum(any(a <= r[0] <= b + 0.1 for a, b in spans) for r in bad)
    say(f"10s of reads, {len(spans)} backups meanwhile: {count(box[0])}")
    say(f"failed reads: {len(bad)}, of which during a backup: {inside}")
finally:
    lab.down()
