"""Master key text form, file handling and HKDF derivations.

The shared vectors are checked against an HKDF written here from RFC 5869 with plain HMAC,
so they do not validate the implementation against itself."""

import base64
import hashlib
import hmac
import json
import os
import stat
from pathlib import Path
from uuid import UUID

import pytest

from ferryway_central.security import keys
from tests.conftest import REPO_ROOT

VECTORS = json.loads((REPO_ROOT / "testdata" / "key-derivation-vectors.json").read_text())


def rfc5869_hkdf_sha256(ikm: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(b"\x00" * 32, ikm, hashlib.sha256).digest()  # no salt -> HashLen zeros
    okm, block = b"", b""
    for counter in range(1, -(-length // 32) + 1):
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        okm += block
    return okm[:length]


def independent_parse(text: str) -> bytes:
    compact = text.replace("-", "")
    return base64.b32decode(compact + "====")


def test_rfc5869_helper_matches_rfc_test_case_3() -> None:
    # RFC 5869 appendix A.3: SHA-256, zero-length salt and info.
    ikm = bytes([0x0B] * 22)
    okm = rfc5869_hkdf_sha256(ikm, b"", 42)
    assert okm.hex() == (
        "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8"
    )


def test_vectors_cover_every_label_kind() -> None:
    vectors = VECTORS["vectors"]
    masters = {v["master_key"] for v in vectors}
    assert len(masters) >= 3
    for master in masters:
        labels = {v["label"] for v in vectors if v["master_key"] == master}
        assert keys.LABEL_DB_SECRETS in labels
        assert keys.LABEL_CATALOG in labels
        assert any(label.startswith(keys.LABEL_REPO_PASSWORD_PREFIX) for label in labels)
        assert any(label.startswith("ferryway/v1/portainer-backup/") for label in labels)


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda v: v["label"][:30])
def test_vectors_independent(vector: dict[str, str]) -> None:
    master = independent_parse(vector["master_key"])
    okm = rfc5869_hkdf_sha256(master, vector["label"].encode())
    assert okm.hex() == vector["expected_hex"]
    if "repository_id" in vector:
        assert vector["label"] == "ferryway/v1/repo-password/" + vector["repository_id"]
        assert base64.urlsafe_b64encode(okm).rstrip(b"=").decode() == vector["expected_password"]
    if "instance_id" in vector:
        assert vector["label"] == "ferryway/v1/portainer-backup/" + vector["instance_id"]
        assert base64.urlsafe_b64encode(okm).rstrip(b"=").decode() == vector["expected_password"]


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda v: v["label"][:30])
def test_vectors_implementation(vector: dict[str, str]) -> None:
    master = keys.parse_master_key(vector["master_key"])
    assert keys.derive(master, vector["label"]).hex() == vector["expected_hex"]
    if "repository_id" in vector:
        repo = UUID(vector["repository_id"])
        assert keys.repository_password(master, repo) == vector["expected_password"]
        upper = UUID(vector["repository_id"].upper())
        assert keys.KeySet(master).repository_password(upper) == vector["expected_password"]
    if "instance_id" in vector:
        instance = UUID(vector["instance_id"].upper())
        password = keys.KeySet(master).portainer_backup_password(instance)
        assert password == vector["expected_password"]
        # The archive's password never opens the restic repository that holds it.
        assert password != keys.KeySet(master).repository_password(instance)


def test_keyset_matches_labels() -> None:
    master = bytes(range(32))
    ks = keys.KeySet(master)
    assert ks.db_secrets == keys.derive(master, "ferryway/v1/db-secrets")
    assert ks.catalog == keys.derive(master, "ferryway/v1/catalog")
    assert repr(ks) == "KeySet(<redacted>)"


def test_text_form() -> None:
    key = keys.generate_master_key()
    text = keys.encode_master_key(key)
    groups = text.split("-")
    assert len(text.replace("-", "")) == 52
    assert len(groups) == 13
    assert all(len(g) == 4 for g in groups)
    assert text == text.upper()
    assert keys.key_groups(key) == groups
    assert keys.parse_master_key(text) == key
    sloppy = " ".join(groups).lower()
    assert keys.parse_master_key(sloppy) == key


@pytest.mark.parametrize(
    "text",
    [
        "",
        "AAAA-AAAA",
        "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAA1",  # '1' not base32
        "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AAAB",  # trailing bits set
    ],
)
def test_parse_rejects(text: str) -> None:
    with pytest.raises(keys.MasterKeyError) as exc:
        keys.parse_master_key(text)
    if text:
        assert text not in str(exc.value)


def test_grouped_setup_code_shape() -> None:
    text = keys.encode_grouped(bytes(16))
    assert len(text.replace("-", "")) == 26
    assert keys.decode_grouped(text.lower(), 16) == bytes(16)


def test_file_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "master.key"
    key = keys.generate_master_key()
    keys.write_master_key_file(path, key)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == keys.encode_master_key(key) + "\n"
    assert keys.read_master_key_file(path) == key
    assert keys.load_keys(path).master == key
    assert [p.name for p in path.parent.iterdir()] == ["master.key"]


def test_file_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "master.key"
    first = keys.generate_master_key()
    keys.write_master_key_file(path, first)
    with pytest.raises(FileExistsError):
        keys.write_master_key_file(path, keys.generate_master_key())
    assert keys.read_master_key_file(path) == first
    assert [p.name for p in tmp_path.iterdir()] == ["master.key"]


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620])
def test_file_refused_when_group_or_world_accessible(tmp_path: Path, mode: int) -> None:
    path = tmp_path / "master.key"
    keys.write_master_key_file(path, bytes(32))
    os.chmod(path, mode)
    with pytest.raises(keys.InsecureKeyFileError) as exc:
        keys.read_master_key_file(path)
    assert "AAAA" not in str(exc.value)


def test_file_with_bad_content(tmp_path: Path) -> None:
    path = tmp_path / "master.key"
    path.write_text("not-a-key-SECRETISH\n")
    path.chmod(0o600)
    with pytest.raises(keys.MasterKeyError) as exc:
        keys.read_master_key_file(path)
    assert "SECRETISH" not in str(exc.value)
