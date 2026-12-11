"""Does a stack contain a database? (specification, "Backup", recognising databases).

The image reference of each container is normalised (lower case; digest and tag removed;
registry host removed, that is a first path component containing ``.`` or ``:`` or equal to
``localhost``; a leading ``library/`` removed) and compared with a list of database images:
the last path component equals an entry or starts with entry + ``-``; entries with a ``/``
match the whole remainder. When unsure the answer is yes: a container whose image reference
is empty or only an image ID, or a Compose service named like a database.

The effective flag is the user's override when set, else the detected value
(:attr:`ferryway_central.db.models.Stack.has_database`).
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

DATABASE_IMAGES: tuple[str, ...] = (
    "postgres",
    "postgresql",
    "postgis",
    "pgvector",
    "timescaledb",
    "mysql",
    "mariadb",
    "percona",
    "percona-server",
    "mongo",
    "mongodb",
    "redis",
    "valkey",
    "keydb",
    "couchdb",
    "couchbase",
    "cassandra",
    "scylla",
    "neo4j",
    "memgraph",
    "influxdb",
    "questdb",
    "clickhouse",
    "elasticsearch",
    "opensearch",
    "cockroach",
    "arangodb",
    "rethinkdb",
    "etcd",
    "rabbitmq",
    "qdrant",
    "mssql/server",
)
"""Built-in list; the setting ``stacks.database_images_extra`` adds entries."""

DATABASE_SERVICE_NAMES = frozenset(
    {"db", "database", "postgres", "mysql", "mariadb", "mongo", "redis"}
)
"""Compose service names that count as a database whatever the image (unsure -> yes)."""

_IMAGE_ID = re.compile(r"^(sha256:)?[0-9a-f]{12,64}$")


def normalise_image(reference: str) -> str:
    """Repository path of an image reference without registry, tag, digest and ``library/``."""
    ref = reference.strip().lower()
    ref = ref.split("@", 1)[0]
    parts = ref.split("/")
    last = parts[-1]
    if ":" in last:
        parts[-1] = last.split(":", 1)[0]
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        parts = parts[1:]
    if len(parts) > 1 and parts[0] == "library":
        parts = parts[1:]
    return "/".join(parts)


def image_matches(reference: str, entries: Iterable[str]) -> bool:
    """True when the normalised ``reference`` matches one of ``entries``."""
    path = normalise_image(reference)
    last = path.rsplit("/", 1)[-1]
    for raw in entries:
        entry = raw.strip().lower()
        if not entry:
            continue
        if "/" in entry:
            if path == entry or path.startswith(entry + "-"):
                return True
        elif last == entry or last.startswith(entry + "-"):
            return True
    return False


@dataclass(frozen=True)
class ContainerFacts:
    image_ref: str
    service: str = ""


def detect(containers: Iterable[ContainerFacts], extra: Iterable[str] = ()) -> bool:
    """Detected "contains a database" value of a stack (see the module docstring)."""
    entries = (*DATABASE_IMAGES, *extra)
    for container in containers:
        ref = container.image_ref.strip()
        if not ref or _IMAGE_ID.match(ref.lower()):
            return True
        if container.service.strip().lower() in DATABASE_SERVICE_NAMES:
            return True
        if image_matches(ref, entries):
            return True
    return False
