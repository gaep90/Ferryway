"""Checks the archive ``POST /api/backup`` answered: a 200 is not proof of a good one
(docs/dev/phase2-portainer-design.md, 2.1 and PB8).

Format of an archive made with a password (``api/crypto/aes.go`` of Portainer 2.39.9 and 2.45.5;
opened by ``spikes/phase2/portainer/open_archive.py`` on both): ``AES256-GCM``, 16 bytes of salt,
12 of nonce, then blocks of 1 MiB each followed by its 16-byte tag, the nonce counting up as one
big-endian number; key by Argon2id (3 passes, 12 MiB, 1 lane). Inside is a ``tar.gz``.

The content is decrypted block by block in memory and never written anywhere. Only names and
sizes are looked at, and none is logged."""

import gzip
import io
import tarfile
import zlib
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

HEADER = b"AES256-GCM"
SALT, NONCE, TAG = 16, 12, 16
BLOCK = 1024 * 1024
GZIP_MAGIC = b"\x1f\x8b"
DATABASES = ("portainer.db", "portainer.edb")
"""``portainer.edb`` when the instance encrypts its own database."""
KEY = "portainer.key"
_DRAIN = 1024 * 1024


class ArchiveError(Exception):
    """The archive does not count as a good copy; ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ClearArchiveError(ArchiveError):
    """The archive is not encrypted at all: it holds every stack's values in clear, so it is
    never kept."""


class _Plain(io.RawIOBase):
    """The decrypted content of ``source``, one block in memory at a time."""

    def __init__(self, source: BinaryIO, password: str) -> None:
        self._source = source
        salt, nonce = source.read(SALT), source.read(NONCE)
        if len(salt) != SALT or len(nonce) != NONCE:
            raise EOFError
        key = Argon2id(salt=salt, length=32, iterations=3, lanes=1, memory_cost=12 * 1024).derive(
            password.encode("ascii")
        )
        self._gcm = AESGCM(key)
        self._nonce = int.from_bytes(nonce, "big")
        self._left = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        if not self._left:
            block = self._source.read(BLOCK + TAG)
            if not block:
                return 0
            nonce = self._nonce.to_bytes(NONCE, "big")
            self._nonce = (self._nonce + 1) % (1 << (8 * NONCE))
            self._left = self._gcm.decrypt(nonce, block, None)
        count = min(len(buffer), len(self._left))
        buffer[:count] = self._left[:count]
        self._left = self._left[count:]
        return count


def _sizes(plain: BinaryIO) -> dict[str, int]:
    """Name and size of every file of the ``tar.gz``, read to its very end: a file cut between
    two encrypted blocks decrypts well, and only the missing end tells."""
    sizes: dict[str, int] = {}
    with gzip.GzipFile(fileobj=plain, mode="rb") as unzipped:
        with tarfile.open(fileobj=unzipped, mode="r|") as tar:
            for member in tar:
                if member.isfile():
                    sizes[member.name.removeprefix("./").lstrip("/")] = member.size
        while unzipped.read(_DRAIN):
            pass
    return sizes


def check(path: Path, password: str) -> None:
    """Raises :class:`ArchiveError`: ``archive_incomplete`` (cut, damaged, encrypted with
    something else, or without Portainer's database or key) or ``archive_unknown_format`` (not
    this format: nothing can be said about it). Blocking: run it in a thread."""
    with path.open("rb") as source:
        start = source.read(len(HEADER))
        if start != HEADER:
            if start.startswith(GZIP_MAGIC):
                raise ClearArchiveError("archive_unknown_format")
            raise ArchiveError("archive_unknown_format" if start else "archive_incomplete")
        try:
            sizes = _sizes(io.BufferedReader(_Plain(source, password), BLOCK))
        except (InvalidTag, EOFError, OSError, tarfile.TarError, zlib.error):
            raise ArchiveError("archive_incomplete") from None
    if not any(sizes.get(name) for name in DATABASES) or not sizes.get(KEY):
        raise ArchiveError("archive_incomplete")
