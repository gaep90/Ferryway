import os
import uuid

import pytest

from ferryway_central.db.models import TotpCredential
from ferryway_central.security import crypto

KEY = bytes(range(32))


def test_round_trip_and_format() -> None:
    aad = crypto.column_aad("t", "c", uuid.UUID(int=1))
    assert aad == "t:c:00000000-0000-0000-0000-000000000001"
    blob = crypto.encrypt(KEY, b"fake-secret", aad)
    assert blob[0] == 0x01
    assert len(blob) == 1 + 12 + len(b"fake-secret") + 16
    assert crypto.decrypt(KEY, blob, aad) == b"fake-secret"
    assert crypto.encrypt(KEY, b"fake-secret", aad)[1:13] != blob[1:13]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda blob, aad, key: (blob, aad + "x", key),
        lambda blob, aad, key: (blob[:-1] + bytes([blob[-1] ^ 1]), aad, key),
        lambda blob, aad, key: (blob, aad, os.urandom(32)),
        lambda blob, aad, key: (b"\x02" + blob[1:], aad, key),
        lambda blob, aad, key: (blob[:10], aad, key),
    ],
)
def test_rejects(mutate: object) -> None:
    aad = "t:c:1"
    blob = crypto.encrypt(KEY, b"fake-secret", aad)
    b, a, k = mutate(blob, aad, KEY)  # type: ignore[operator]
    with pytest.raises(crypto.DecryptionError) as exc:
        crypto.decrypt(k, b, a)
    assert "fake-secret" not in str(exc.value)


def test_seal_binds_row_and_column() -> None:
    row = TotpCredential(user_id=uuid.uuid4())
    assert row.id is not None
    crypto.seal(KEY, row, "secret", b"FAKETOTPSECRET")
    assert crypto.unseal(KEY, row, "secret") == b"FAKETOTPSECRET"
    other = TotpCredential(user_id=row.user_id, secret=row.secret)
    with pytest.raises(crypto.DecryptionError):
        crypto.unseal(KEY, other, "secret")
