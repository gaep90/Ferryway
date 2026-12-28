"""Master key and the keys derived from it.

The master key is 32 random bytes. Its text form is RFC 4648 base32 without padding, upper
case, in groups of 4 characters joined by ``-`` (52 characters, 13 groups). Derived keys use
HKDF-SHA256 (RFC 5869) without salt, 32 bytes, with the ``info`` labels below. The shared test
vectors live in ``testdata/key-derivation-vectors.json`` at the repository root.

Error messages never contain key material.
"""

import base64
import os
import secrets
import stat
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MASTER_KEY_BYTES = 32
DERIVED_KEY_BYTES = 32

LABEL_DB_SECRETS = "ferryway/v1/db-secrets"
LABEL_CATALOG = "ferryway/v1/catalog"
LABEL_DEFINITION_HMAC = "ferryway/v1/definition-hmac"
LABEL_REPO_PASSWORD_PREFIX = "ferryway/v1/repo-password/"  # noqa: S105 - HKDF label
LABEL_PORTAINER_BACKUP_PREFIX = "ferryway/v1/portainer-backup/"

_GROUP = 4


class MasterKeyError(Exception):
    """The master key text or file is invalid. The message never contains the key."""


class InsecureKeyFileError(MasterKeyError):
    """The master key file is accessible by group or others."""


# --- text form -------------------------------------------------------------------------


def encode_grouped(data: bytes) -> str:
    """Base32 (no padding, upper case) in groups of 4 joined by ``-``."""
    text = base64.b32encode(data).decode("ascii").rstrip("=")
    return "-".join(text[i : i + _GROUP] for i in range(0, len(text), _GROUP))


def decode_grouped(text: str, length: int) -> bytes:
    """Inverse of :func:`encode_grouped`; ignores case, spaces and dashes.

    Raises :class:`MasterKeyError` unless ``text`` is the canonical encoding of exactly
    ``length`` bytes.
    """
    compact = "".join(text.split()).replace("-", "").upper()
    expected_chars = -(-length * 8 // 5)
    if len(compact) != expected_chars:
        raise MasterKeyError("wrong length")
    padded = compact + "=" * (-len(compact) % 8)
    try:
        data = base64.b32decode(padded)
    except ValueError:
        raise MasterKeyError("invalid characters") from None
    if len(data) != length or base64.b32encode(data).decode("ascii").rstrip("=") != compact:
        raise MasterKeyError("not a valid encoding")
    return data


def generate_master_key() -> bytes:
    """New random master key (32 bytes)."""
    return secrets.token_bytes(MASTER_KEY_BYTES)


def encode_master_key(key: bytes) -> str:
    """Text form of a master key: 13 groups of 4 base32 characters."""
    if len(key) != MASTER_KEY_BYTES:
        raise MasterKeyError("wrong master key length")
    return encode_grouped(key)


def parse_master_key(text: str) -> bytes:
    """Master key from its text form (case, spaces and dashes ignored)."""
    return decode_grouped(text, MASTER_KEY_BYTES)


def key_groups(key: bytes) -> list[str]:
    """The 13 groups of the text form, for the "retype two groups" confirmation."""
    return encode_master_key(key).split("-")


# --- file ------------------------------------------------------------------------------


def write_master_key_file(path: Path, key: bytes) -> None:
    """Write the key text form plus newline with mode 0600, atomically, never overwriting.

    Raises :class:`FileExistsError` if ``path`` already exists.
    """
    text = (encode_master_key(key) + "\n").encode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            os.write(fd, text)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(tmp, path)  # fails if path exists: no clobbering
    finally:
        tmp.unlink(missing_ok=True)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def read_master_key_file(path: Path) -> bytes:
    """Read and parse the master key file.

    Raises :class:`InsecureKeyFileError` if the file grants any permission to group or
    others, :class:`MasterKeyError` if the content is invalid, :class:`FileNotFoundError`
    if it does not exist.
    """
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise MasterKeyError(f"master key file is not a regular file: {path}")
    if st.st_mode & 0o077:
        raise InsecureKeyFileError(
            f"master key file {path} is accessible by group or others "
            f"(mode {stat.S_IMODE(st.st_mode):04o}); run: chmod 600 {path}"
        )
    try:
        return parse_master_key(path.read_text(encoding="ascii"))
    except (MasterKeyError, UnicodeDecodeError):
        raise MasterKeyError(f"master key file {path} does not contain a valid key") from None


# --- derivation ------------------------------------------------------------------------


def derive(master_key: bytes, label: str) -> bytes:
    """HKDF-SHA256, no salt, 32 bytes, ``info`` = UTF-8 ``label``."""
    if len(master_key) != MASTER_KEY_BYTES:
        raise MasterKeyError("wrong master key length")
    hkdf = HKDF(algorithm=hashes.SHA256(), length=DERIVED_KEY_BYTES, salt=None, info=label.encode())
    return hkdf.derive(master_key)


def repo_password_label(repository_id: UUID) -> str:
    """HKDF label of the restic password of a repository."""
    return LABEL_REPO_PASSWORD_PREFIX + str(repository_id).lower()


def repository_password(master_key: bytes, repository_id: UUID) -> str:
    """restic password of a repository: derived bytes, base64url without padding."""
    raw = derive(master_key, repo_password_label(repository_id))
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def catalog_password(master_key: bytes) -> str:
    """restic password of the catalog repositories: the catalog key, base64url without
    padding (same encoding as :func:`repository_password`)."""
    raw = derive(master_key, LABEL_CATALOG)
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def portainer_backup_password(master_key: bytes, instance_id: UUID) -> str:
    """Password Portainer encrypts the backup of its configuration with: derived bytes,
    base64url without padding. The restic repository that holds the archive has its own
    (:func:`repository_password` with the instance's id)."""
    raw = derive(master_key, LABEL_PORTAINER_BACKUP_PREFIX + str(instance_id).lower())
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


@dataclass(frozen=True, repr=False, eq=False)
class KeySet:
    """The loaded master key and the keys derived from it. ``repr`` hides everything."""

    master: bytes
    db_secrets: bytes = field(init=False)
    catalog: bytes = field(init=False)
    definition_hmac: bytes = field(init=False)
    """HMAC-SHA256 key of saved stack definitions (version identity, masking tags)."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "db_secrets", derive(self.master, LABEL_DB_SECRETS))
        object.__setattr__(self, "catalog", derive(self.master, LABEL_CATALOG))
        object.__setattr__(self, "definition_hmac", derive(self.master, LABEL_DEFINITION_HMAC))

    def repository_password(self, repository_id: UUID) -> str:
        """restic password of ``repository_id``."""
        return repository_password(self.master, repository_id)

    def portainer_backup_password(self, instance_id: UUID) -> str:
        """Password of the configuration archives of a Portainer instance."""
        return portainer_backup_password(self.master, instance_id)

    def catalog_password(self) -> str:
        """restic password of the catalog repositories."""
        return catalog_password(self.master)

    def __repr__(self) -> str:
        return "KeySet(<redacted>)"


def load_keys(path: Path) -> KeySet:
    """Read the master key file and derive the key set."""
    return KeySet(read_master_key_file(path))
