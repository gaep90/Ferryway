"""Can the central check an encrypted archive by itself? Opens Portainer's format as its source
describes it (api/crypto/aes.go, not FIPS): "AES256-GCM", 16 bytes of salt, 12 of nonce, then
blocks of 1 MiB + 16, the nonce counting up as one big-endian number; key by Argon2id (t=3,
m=12 MiB, p=1). Needs ``cryptography`` (the central's version). Names only are printed.
Usage: open_archive.py <version> (starts one server) """

import io
import sys
import tarfile
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

HEADER, BLOCK = b"AES256-GCM", 1024 * 1024 + 16


def plain(stream, password):
    """The decrypted blocks, one by one."""
    if stream.read(len(HEADER)) != HEADER:
        raise ValueError("not an encrypted Portainer archive")
    salt, nonce = stream.read(16), int.from_bytes(stream.read(12), "big")
    key = Argon2id(salt=salt, length=32, iterations=3, lanes=1, memory_cost=12 * 1024).derive(password)
    gcm = AESGCM(key)
    while block := stream.read(BLOCK):
        yield gcm.decrypt(nonce.to_bytes(12, "big"), block, None)
        nonce += 1


if __name__ == "__main__":
    import lab as l
    from lab import Lab, check, run, say

    lab = Lab(sys.argv[1])
    try:
        lab.down()
        run("docker", "network", "create", lab.net)
        lab.portainer("portainer")
        l.ENGINES.clear()
        lab.setup()
        say(f"Portainer CE {lab.version}")
        # A custom template of 3 MB of random text, so that the archive has several blocks.
        import secrets as s

        lab.must("POST", "/api/custom_templates/create/string", {
            "title": "example", "description": "example", "platform": 1, "type": 2,
            "fileContent": "services:\n  a:\n    image: example\n# " + s.token_hex(3_000_000)})  # fmt: skip
        data = lab.call("POST", "/api/backup", {"password": "invented"}, raw=True)[1]
        t = time.time()
        clear = b"".join(plain(io.BytesIO(data), b"invented"))
        with tarfile.open(fileobj=io.BytesIO(clear), mode="r:gz") as tar:
            names = {n.lstrip("./") for n in tar.getnames()}
        say(f"  {len(data)} bytes, {(len(data) - 38) // BLOCK + 1} blocks, opened in {time.time() - t:.2f}s")
        check({"portainer.db", "portainer.key"} <= names, "the database and the key are inside")
        for what, bad, pw in (("wrong password", data, b"other"), ("cut in a block", data[:-7], b"invented")):
            try:
                list(plain(io.BytesIO(bad), pw))
                check(False, what + ": refused")
            except InvalidTag:
                check(True, what + ": refused")
    finally:
        lab.down()
