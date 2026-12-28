"""Backups that follow each other within one second: is every archive answered with 200 whole?
Usage: rapid.py <version>. One server, no nodes; archives without a password, names only."""

import io
import sys
import tarfile
import time

import lab as l
from lab import Lab, run, say

lab = Lab(sys.argv[1])


def series(pause):
    whole, broken, other = 0, {}, 0
    for _ in range(40):
        status, data, _ = lab.call("POST", "/api/backup", {"password": ""}, raw=True)
        if status != 200:
            other += 1
        else:
            try:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                    names = {n.lstrip("./") for n in tar.getnames()}
                missing = {"portainer.db", "portainer.key"} - names
            except (tarfile.TarError, EOFError, OSError):
                missing = {"unreadable archive"}
            if missing:
                for n in missing:
                    broken[n] = broken.get(n, 0) + 1
            else:
                whole += 1
        time.sleep(pause)
    return f"whole {whole}, answered 200 but missing {broken or 'nothing'}, other answers {other}"


try:
    lab.down()
    run("docker", "network", "create", lab.net)
    lab.portainer("portainer")
    l.ENGINES.clear()  # no environments
    lab.setup()
    say(f"Portainer CE {lab.version}, 40 backups per line, one after the other")
    say(f"no pause:   {series(0)}")
    say(f"1.1s apart: {series(1.1)}")
finally:
    lab.down()
