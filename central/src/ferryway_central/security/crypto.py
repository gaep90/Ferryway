"""AES-256-GCM encryption of secret database columns.

Stored format: ``0x01 | nonce (12 bytes) | ciphertext + tag``. The associated data binds a
value to its place, ``"<table>:<column>:<row-uuid>"``, so it cannot be moved to another row or
column. Use the db-secrets key (:attr:`ferryway_central.security.keys.KeySet.db_secrets`).
"""

import os
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FORMAT_V1 = 0x01
NONCE_BYTES = 12
_TAG_BYTES = 16


class DecryptionError(Exception):
    """A stored value cannot be decrypted (wrong key, tampered or moved)."""


def column_aad(table: str, column: str, row_id: UUID) -> str:
    """Associated data for a column value."""
    return f"{table}:{column}:{str(row_id).lower()}"


def encrypt(key: bytes, plaintext: bytes, aad: str) -> bytes:
    """Encrypt ``plaintext`` with a fresh random nonce."""
    nonce = os.urandom(NONCE_BYTES)
    return bytes([FORMAT_V1]) + nonce + AESGCM(key).encrypt(nonce, plaintext, aad.encode())


def decrypt(key: bytes, blob: bytes, aad: str) -> bytes:
    """Decrypt a value produced by :func:`encrypt`; raises :class:`DecryptionError`."""
    if len(blob) < 1 + NONCE_BYTES + _TAG_BYTES or blob[0] != FORMAT_V1:
        raise DecryptionError("unsupported encrypted value")
    nonce, data = blob[1 : 1 + NONCE_BYTES], blob[1 + NONCE_BYTES :]
    try:
        return AESGCM(key).decrypt(nonce, data, aad.encode())
    except InvalidTag:
        raise DecryptionError("encrypted value cannot be decrypted") from None


def seal(key: bytes, row: Any, column: str, plaintext: bytes) -> None:
    """Encrypt ``plaintext`` into attribute ``column`` of ORM object ``row``.

    ``row`` needs ``__tablename__`` and an ``id`` (models assign one at construction).
    """
    setattr(row, column, encrypt(key, plaintext, column_aad(row.__tablename__, column, row.id)))


def unseal(key: bytes, row: Any, column: str) -> bytes:
    """Decrypt attribute ``column`` of ORM object ``row``."""
    blob = getattr(row, column)
    if blob is None:
        raise DecryptionError("no value")
    return decrypt(key, blob, column_aad(row.__tablename__, column, row.id))
