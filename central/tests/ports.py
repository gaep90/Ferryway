"""Local TCP ports for tests, disjoint between parallel test workers.

A port taken with ``bind(0)`` and released at once can be handed to another worker's
``bind(0)`` before the test uses it. Each worker (``PYTEST_XDIST_WORKER`` = ``gw<n>``) instead
draws from its own block below the kernel's ephemeral range (32768 and up), where no
outgoing connection or ``bind(0)`` lands.
"""

import itertools
import os
import socket

BASE = 20000
BLOCK = 500


def _worker_index() -> int:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
    return int(worker.removeprefix("gw") or 0)


_START = BASE + _worker_index() * BLOCK
_next = itertools.cycle(range(_START, _START + BLOCK))


def free_port() -> int:
    """A port of this worker's block that nothing listens on now."""
    for _ in range(BLOCK):
        port = next(_next)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in this worker's block")
