"""Copy of the SQLite database before a schema migration (sqlite3 online backup API)."""

import os
import sqlite3
from pathlib import Path

from ferryway_central.clock import utcnow


def backup_sqlite(db_path: Path, backup_dir: Path, revision: str) -> Path:
    """Copy ``db_path`` into ``backup_dir`` and return the copy's path.

    The name records the UTC time and the schema revision being replaced:
    ``ferryway-<YYYYmmddTHHMMSSffffffZ>-<revision>.sqlite``. The copy is a consistent snapshot
    even while other connections are open, has mode 0600 and is never pruned automatically.
    """
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe_rev = "".join(c if c.isalnum() or c in "-_" else "_" for c in revision)[:40]
    stamp = utcnow().strftime("%Y%m%dT%H%M%S%fZ")
    target = backup_dir / f"ferryway-{stamp}-{safe_rev}.sqlite"
    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    src = sqlite3.connect(db_path)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return target
