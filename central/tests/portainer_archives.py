"""Archives as ``POST /api/backup`` of Portainer answers them (the format of
:mod:`ferryway_central.portainer.archive`), with invented content."""

import gzip
import io
import os
import tarfile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from tests.secrets_fixtures import PORTAINER_ENV_SECRET

BLOCK = 1024 * 1024

FILES = {
    "portainer.db": b"invented database " + PORTAINER_ENV_SECRET.encode(),
    "portainer.key": b"invented key",
    "compose/7/stack.env": f"APP_SECRET={PORTAINER_ENV_SECRET}\n".encode(),
}


def tar_gz(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return gzip.compress(out.getvalue(), 1)


def encrypt(clear: bytes, password: str, header: bytes = b"AES256-GCM") -> bytes:
    salt, nonce = os.urandom(16), int.from_bytes(os.urandom(12), "big")
    key = Argon2id(salt=salt, length=32, iterations=3, lanes=1, memory_cost=12 * 1024).derive(
        password.encode()
    )
    out = [header, salt, nonce.to_bytes(12, "big")]
    for i, start in enumerate(range(0, len(clear), BLOCK)):
        counter = ((nonce + i) % (1 << 96)).to_bytes(12, "big")
        out.append(AESGCM(key).encrypt(counter, clear[start : start + BLOCK], None))
    return b"".join(out)


def archive(password: str, files: dict[str, bytes] | None = None) -> bytes:
    return encrypt(tar_gz(FILES if files is None else files), password)
