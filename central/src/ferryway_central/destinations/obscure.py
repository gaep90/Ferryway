"""rclone's reversible password obscuring, in Python.

rclone refuses a clear password in a ``pass`` option ("input too short when revealing password
- is it obscured?", stage 5 check D1), so the central obscures it when it builds a process
environment. Algorithm (rclone ``fs/config/obscure``, documented at
https://rclone.org/commands/rclone_obscure/ as reversible, "not a secure way of encrypting"):
AES-256-CTR with a key fixed in rclone's source, a random 16-byte IV, output
``base64url(IV || ciphertext)`` without padding. The unit test checks a value produced by
``rclone obscure`` 1.76.1, and the integration test checks ``rclone reveal`` of ours.

Obscuring protects nothing: the protection is that only the central's user can read
``/proc/<pid>/environ``. Obscured values are never stored.
"""

import base64
import os

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_KEY = bytes.fromhex("9c935b48730a554d6bfd7c63c886a92bd390198eb8128afbf4de162b8b95f638")
_IV_BYTES = 16


def obscure(value: str, iv: bytes | None = None) -> str:
    """The obscured form of ``value`` (``iv`` only for tests)."""
    iv = iv if iv is not None else os.urandom(_IV_BYTES)
    enc = Cipher(algorithms.AES(_KEY), modes.CTR(iv)).encryptor()
    data = enc.update(value.encode("utf-8")) + enc.finalize()
    return base64.urlsafe_b64encode(iv + data).decode("ascii").rstrip("=")


def reveal(value: str) -> str:
    """Inverse of :func:`obscure`; raises ``ValueError`` on a malformed value."""
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(raw) < _IV_BYTES:
        raise ValueError("input too short")
    dec = Cipher(algorithms.AES(_KEY), modes.CTR(raw[:_IV_BYTES])).decryptor()
    return (dec.update(raw[_IV_BYTES:]) + dec.finalize()).decode("utf-8")
