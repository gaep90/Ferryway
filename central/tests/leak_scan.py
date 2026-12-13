"""Shared scanner of the secrets suite (``test_secrets_suite.py``): a registry of invented
secret values (canaries) and a scan of every place one could surface.

Each canary is searched as is, JSON-escaped, URL-encoded, hex-encoded and base64/base64url
encoded at the three byte offsets. Binary keys are also searched as raw bytes and in base32
(grouped and ungrouped). Every run of base64url text long enough to be an rclone obscured value
is revealed (rclone's obscuring is reversible) and searched too. A hit is reported by canary
kind, collector, location and form, never by value, so a failing assertion cannot print a
secret.

Collectors (all fed by the test):

- ``responses``: every API answer, recorded by a client hook, located as ``METHOD path`` plus
  ``status``, ``header <name>`` or ``body``;
- ``access_log``: the request line uvicorn would log for each recorded request;
- ``log``: every captured log record, formatted like the server formats it, with tracebacks;
- ``stderr``: what the process wrote to its standard streams (child programs included);
- ``db``: every column of every row, located as ``table.column``;
- ``db_file``: the raw bytes of the SQLite file and its journal (``-wal``);
- any other named text the test adds (alert texts, tool argument logs, catalog export).
"""

import base64
import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx2 as httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy import select

from ferryway_central.db.engine import create_engine
from ferryway_central.db.models import Base
from ferryway_central.destinations import obscure
from ferryway_central.security.keys import encode_grouped

MIN_LENGTH = 12
SERVER_FORMAT = logging.Formatter("%(levelname)s:%(name)s:%(message)s")


def _base64_forms(value: bytes) -> list[tuple[str, str]]:
    """Substrings any base64 encoding of ``value`` contains, whatever bytes come before it:
    the characters that depend only on ``value`` at each of the three alignments."""
    out: list[tuple[str, str]] = []
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + value).decode()
        start = -(-offset * 4 // 3)  # characters touched by the leading bytes
        end = (offset + len(value)) // 3 * 4  # the last full group
        middle = encoded[start:end]
        if len(middle) >= 8:
            out.append((f"base64@{offset}", middle))
            urlsafe = middle.replace("+", "-").replace("/", "_")
            if urlsafe != middle:
                out.append((f"base64url@{offset}", urlsafe))
    return out


def _unique(found: dict[str, str]) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for name, text in found.items():
        if text not in seen:
            seen.add(text)
            out.append((name, text))
    return out


def forms(value: str) -> list[tuple[str, str]]:
    """``(form name, text)`` for every form a canary is searched in."""
    raw = value.encode()
    found: dict[str, str] = {"raw": value}
    found["json"] = json.dumps(value)[1:-1]
    found["json_ascii"] = json.dumps(value, ensure_ascii=True)[1:-1]
    found["url"] = quote(value, safe="")
    found["url_plus"] = quote_plus(value, safe="")
    found["hex"] = raw.hex()
    found["HEX"] = raw.hex().upper()
    found.update(_base64_forms(raw))
    return _unique(found)


def binary_forms(raw: bytes) -> list[tuple[str, str]]:
    """``(form name, text)`` for a binary key: its bytes, hex, base32 (grouped by four with
    dashes, as the central shows keys, and ungrouped, both cases) and base64."""
    b32 = base64.b32encode(raw).decode().rstrip("=")
    found: dict[str, str] = {"bytes": raw.decode("latin-1")}
    found["hex"] = raw.hex()
    found["HEX"] = raw.hex().upper()
    found["base32"] = b32
    found["base32_lower"] = b32.lower()
    found["base32_grouped"] = encode_grouped(raw)
    found["base32_grouped_lower"] = encode_grouped(raw).lower()
    found.update(_base64_forms(raw))
    return _unique(found)


# rclone obscured values: base64url (no padding) of a 16-byte IV and the encrypted text.
_OBSCURED = re.compile(r"[A-Za-z0-9_-]{24,}")
# The scanner reverses rclone's obscuring with its fixed key (public in rclone's source).
_OBSCURE_KEY = obscure._KEY


def revealed(text: str) -> Iterator[str]:
    """What every base64url run of ``text`` reveals to, read as an rclone obscured value
    (bytes as latin-1; runs that do not decode are skipped)."""
    for match in _OBSCURED.finditer(text):
        run = match.group(0)
        if len(run) % 4 == 1:
            run = run[:-1]  # cannot be base64; the last character belongs to something else
        try:
            raw = base64.urlsafe_b64decode(run + "=" * (-len(run) % 4))
        except ValueError:
            continue
        dec = Cipher(algorithms.AES(_OBSCURE_KEY), modes.CTR(raw[:16])).decryptor()
        yield (dec.update(raw[16:]) + dec.finalize()).decode("latin-1")


@dataclass(frozen=True)
class Hit:
    kind: str
    collector: str
    location: str
    form: str

    def __str__(self) -> str:
        return f"{self.kind} in {self.collector} at {self.location} ({self.form})"


Allowed = Callable[[str, str, str], bool]
"""``allowed(kind, collector, location)``: True where a canary of that kind may appear."""


def nowhere(_kind: str, _collector: str, _location: str) -> bool:
    return False


@dataclass
class Canaries:
    """Registered invented secrets by kind, each with the forms it is searched in."""

    by_kind: dict[str, list[list[tuple[str, str]]]] = field(
        default_factory=lambda: defaultdict(list)
    )

    def add(self, kind: str, *values: str) -> None:
        for value in values:
            if len(value) < MIN_LENGTH:
                raise ValueError(f"a {kind} canary is shorter than {MIN_LENGTH} characters")
            self.by_kind[kind].append(forms(value))

    def add_binary(self, kind: str, *values: bytes) -> None:
        """Binary keys: searched as bytes, hex, base32 and base64 (not as text)."""
        for value in values:
            if len(value) < MIN_LENGTH:
                raise ValueError(f"a {kind} canary is shorter than {MIN_LENGTH} bytes")
            self.by_kind[kind].append(binary_forms(value))

    def kinds(self) -> set[str]:
        return set(self.by_kind)

    def search(self, text: str | bytes) -> Iterator[tuple[str, str]]:
        """``(kind, form)`` of every canary found in ``text``, also inside rclone obscured
        values (form ``obscured:<form>``)."""
        if isinstance(text, bytes):
            text = text.decode("latin-1")
        yield from self._search(text, "")
        for clear in revealed(text):
            yield from self._search(clear, "obscured:")

    def _search(self, text: str, prefix: str) -> Iterator[tuple[str, str]]:
        for kind, values in self.by_kind.items():
            for value_forms in values:
                for name, form in value_forms:
                    if form in text:
                        yield kind, prefix + name
                        break


@dataclass
class Scan:
    """Texts gathered from every collector, scanned against the canaries."""

    canaries: Canaries
    texts: list[tuple[str, str, str | bytes]] = field(default_factory=list)

    def add(self, collector: str, location: str, text: str | bytes) -> None:
        self.texts.append((collector, location, text))

    def add_many(self, collector: str, items: Iterable[tuple[str, str | bytes]]) -> None:
        for location, text in items:
            self.add(collector, location, text)

    def collectors(self) -> set[str]:
        return {collector for collector, _, _ in self.texts}

    def hits(self, allowed: Allowed = nowhere) -> list[Hit]:
        found: set[Hit] = set()
        for collector, location, text in self.texts:
            for kind, form in self.canaries.search(text):
                if not allowed(kind, collector, location):
                    found.add(Hit(kind, collector, location, form))
        return sorted(found, key=str)

    def assert_clean(self, allowed: Allowed = nowhere) -> None:
        hits = self.hits(allowed)
        assert not hits, "secret found: " + "; ".join(str(h) for h in hits)


class Recorder:
    """httpx response hook: keeps every answer and the request line of every request.

    An answer is split into its status line, each header and the body, so an allowed
    appearance can be limited to one of them (a session token in ``Set-Cookie`` only)."""

    def __init__(self) -> None:
        self.responses: list[tuple[str, str]] = []
        self.requests: list[tuple[str, str]] = []
        self.parts: list[tuple[str, str]] = []

    def __call__(self, response: httpx.Response, label: str = "") -> None:
        response.read()
        request = response.request
        target = request.url.raw_path.decode("latin-1")
        self.requests.append(
            (request.url.path, f'127.0.0.1:50000 - "{request.method} {target} HTTP/1.1"')
        )
        where = f"{label}{request.method} {request.url.path}"
        status = f"{response.status_code} {response.reason_phrase}"
        self.responses.append((where, status))
        self.parts.append((f"{where} status", status))
        for name, value in response.headers.multi_items():
            self.parts.append((f"{where} header {name.lower()}", f"{name}: {value}"))
        self.parts.append((f"{where} body", response.content.decode("latin-1")))

    def attach(self, client: Any, label: str = "") -> None:
        """Record ``client``'s answers; ``label`` (a browser or client name) starts their
        locations, so a rule can tell two clients' answers apart."""
        prefix = f"{label} " if label else ""

        def hook(response: httpx.Response) -> None:
            self(response, prefix)

        hooks = client.event_hooks
        hooks["response"] = [*hooks.get("response", []), hook]
        client.event_hooks = hooks

    def into(self, scan: Scan) -> None:
        scan.add_many("responses", self.parts)
        scan.add_many("access_log", self.requests)


def log_texts(records: Iterable[logging.LogRecord]) -> list[tuple[str, str]]:
    """Each record as the server would write it: message, arguments and traceback."""
    out = []
    for i, record in enumerate(records):
        text = SERVER_FORMAT.format(record)
        if record.exc_info and not record.exc_text:
            text += "\n" + SERVER_FORMAT.formatException(record.exc_info)
        out.append((f"record {i} {record.levelname} ({record.name})", text))
    return out


async def dump_tables(url: str) -> list[tuple[str, str | bytes]]:
    """Every value of every row, located as ``table.column``; binary values as bytes."""
    engine = create_engine(url)
    out: list[tuple[str, str | bytes]] = []
    try:
        async with engine.connect() as conn:
            for table in Base.metadata.sorted_tables:
                columns = list(table.columns)
                for row in await conn.execute(select(table)):
                    for column, value in zip(columns, row, strict=True):
                        if value is None:
                            continue
                        text = value if isinstance(value, bytes) else str(value)
                        out.append((f"{table.name}.{column.name}", text))
    finally:
        await engine.dispose()
    return out


def files_under(directory: Path) -> list[tuple[str, bytes]]:
    """Raw bytes of every file below ``directory`` (none when it does not exist)."""
    if not directory.is_dir():
        return []
    return [
        (str(p.relative_to(directory)), p.read_bytes())
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    ]


def sqlite_files(database_url: str) -> list[tuple[str, bytes]]:
    """Raw bytes of the SQLite database and its journal files (empty for PostgreSQL)."""
    if not database_url.startswith("sqlite"):
        return []
    path = Path(database_url.split("///", 1)[1])
    return [
        (p.name, p.read_bytes()) for p in sorted(path.parent.glob(path.name + "*")) if p.is_file()
    ]
