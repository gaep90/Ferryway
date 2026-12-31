"""Stage 5 units: rclone's obscuring, destination validation and environment per kind, safe
error messages, the data path shape and the method table. All values are invented."""

import asyncio
import gc
from pathlib import Path

import pytest

from ferryway_central.destinations import authz, kinds, obscure, probe, rclone
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.restic import ResticProcess
from tests import fake_tools

# Produced by `rclone obscure` 1.76.1 (rclone/rclone:1.76.1) for the value below.
RCLONE_VECTOR = "dDX-qLxHO4ye_OoU8djsrUeMxNsdEppJcF8KHpayB-AgzUz6-2CWNoOBMckN"
RCLONE_VECTOR_CLEAR = 'test-only-pass, with:"$ space'
PASSWORD = "test-only-pass-1"  # noqa: S105 - fake test value
CA_PEM_HEADER = "-----BEGIN CERTIFICATE-----"


def test_reveal_matches_rclone() -> None:
    assert obscure.reveal(RCLONE_VECTOR) == RCLONE_VECTOR_CLEAR


def test_obscure_round_trip_and_random_iv() -> None:
    a, b = obscure.obscure(PASSWORD), obscure.obscure(PASSWORD)
    assert a != b
    assert obscure.reveal(a) == obscure.reveal(b) == PASSWORD
    fixed = obscure.obscure(RCLONE_VECTOR_CLEAR, iv=bytes(16))
    assert obscure.reveal(fixed) == RCLONE_VECTOR_CLEAR
    with pytest.raises(ValueError):
        obscure.reveal("abc")


def _env_names(kind: str, params: dict[str, object], secrets: dict[str, str]) -> list[str]:
    s = kinds.validate(kind, "ferryway", params, secrets)
    return sorted(kinds.rclone_env(s, "/run/ferryway/rclone/x.ca.pem"))


def test_env_names_per_kind() -> None:
    p = "RCLONE_CONFIG_DEST_"
    assert _env_names("local", {"path": "/srv/ferryway-backup"}, {}) == [p + "TYPE"]
    assert _env_names(
        "smb",
        {"host": "nas.example.test", "user": "backup", "share": "backup", "domain": "WORK"},
        {"password": PASSWORD},
    ) == [p + k for k in ("DOMAIN", "HOST", "PASS", "PORT", "TYPE", "USER")]
    assert _env_names(
        "sftp",
        {"host": "192.0.2.20", "user": "backup", "host_keys": fake_tools.HOST_KEY},
        {"password": PASSWORD},
    ) == [p + k for k in ("HOST", "HOST_KEYS", "PASS", "PORT", "SHELL_TYPE", "TYPE", "USER")]
    assert _env_names(
        "ftp",
        {"host": "ftp.example.test", "user": "backup", "tls12_only": True},
        {"password": PASSWORD},
    ) == [p + k for k in ("DISABLE_TLS13", "EXPLICIT_TLS", "HOST", "PASS", "PORT", "TYPE", "USER")]
    assert _env_names(
        "ftp", {"host": "ftp.example.test", "user": "backup", "tls": "implicit"}, {"password": "x"}
    ) == [p + k for k in ("HOST", "PASS", "PORT", "TLS", "TYPE", "USER")]
    assert _env_names(
        "s3",
        {
            "provider": "Other",
            "endpoint": "http://198.51.100.7:3900",
            "region": "garage",
            "bucket": "ferryway-example",
        },
        {"access_key_id": "GKexample", "secret_access_key": "secret-example"},
    ) == [
        p + k
        for k in (
            "ACCESS_KEY_ID",
            "ENDPOINT",
            "FORCE_PATH_STYLE",
            "PROVIDER",
            "REGION",
            "SECRET_ACCESS_KEY",
            "TYPE",
        )
    ]


def test_nfs_goes_through_the_helper() -> None:
    s = kinds.validate(
        "nfs", "ferryway", {"host": "nas.example.test", "export": "/volume1/backup/"}, {}
    )
    env = kinds.rclone_env(s)
    assert env["RCLONE_CONFIG_DEST_TYPE"] == "sftp"
    assert env["RCLONE_CONFIG_DEST_SSH"] == kinds.NFS_PROGRAM
    assert env["FERRYWAY_NFS_HOST"] == "nas.example.test"
    assert env["FERRYWAY_NFS_EXPORT"] == "/volume1/backup"
    assert "FERRYWAY_NFS_UID" not in env and "FERRYWAY_NFS_GID" not in env
    assert kinds.remote_root(s) == "DEST:ferryway"
    owned = {"host": "nas.example.test", "export": "/e", "uid": 0, "gid": 100}
    env = kinds.rclone_env(kinds.validate("nfs", "ferryway", owned, {}))
    assert (env["FERRYWAY_NFS_UID"], env["FERRYWAY_NFS_GID"]) == ("0", "100")


def test_values_and_obscured_password() -> None:
    s = kinds.validate(
        "smb",
        "ferryway",
        {"host": "NAS.example.test", "user": "backup", "share": "backup"},
        {"password": PASSWORD},
    )
    env = kinds.rclone_env(s)
    assert env["RCLONE_CONFIG_DEST_HOST"] == "nas.example.test"
    assert env["RCLONE_CONFIG_DEST_PORT"] == "445"
    assert PASSWORD not in env.values()
    assert obscure.reveal(env["RCLONE_CONFIG_DEST_PASS"]) == PASSWORD
    assert kinds.remote_root(s) == "DEST:backup/ferryway"
    assert kinds.remote_repos(s) == "DEST:backup/ferryway/repos"
    hidden = kinds.secret_values(s, env)
    assert PASSWORD in hidden and env["RCLONE_CONFIG_DEST_PASS"] in hidden


def test_ftp_defaults_explicit_tls_and_plain_ftp() -> None:
    s = kinds.validate(
        "ftp", "ferryway", {"host": "ftp.example.test", "user": "u"}, {"password": "p"}
    )
    assert s.params["tls"] == "explicit" and s.params["port"] == 21
    s = kinds.validate(
        "ftp",
        "ferryway",
        {"host": "ftp.example.test", "user": "u", "tls": "implicit"},
        {"password": "p"},
    )
    assert s.params["port"] == 990
    s = kinds.validate(
        "ftp",
        "x",
        {"host": "ftp.example.test", "user": "u", "tls": "none", "tls12_only": True},
        {"password": "p"},
    )
    assert s.params["tls12_only"] is False
    assert "RCLONE_CONFIG_DEST_EXPLICIT_TLS" not in kinds.rclone_env(s)


def test_sftp_key_is_one_line_and_replaces_password() -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    pem = (
        ed25519.Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        )
        .decode()
    )
    params = {"host": "sftp.example.test", "user": "u", "host_keys": fake_tools.HOST_KEY}
    s = kinds.validate("sftp", "ferryway", params, {"private_key": pem}, {"password": "old"})
    assert "password" not in s.secrets
    env = kinds.rclone_env(s)
    assert "\n" not in env["RCLONE_CONFIG_DEST_KEY_PEM"]
    assert "\\n" in env["RCLONE_CONFIG_DEST_KEY_PEM"]
    assert "RCLONE_CONFIG_DEST_PASS" not in env
    # Write-only: nothing given keeps the stored key.
    again = kinds.validate("sftp", "ferryway", params, {}, s.secrets)
    assert again.secrets == s.secrets


@pytest.mark.parametrize(
    ("kind", "params", "secrets", "field"),
    [
        ("local", {"path": "relative/path"}, {}, "path"),
        ("local", {"path": "/srv/../etc"}, {}, "path"),
        ("smb", {"host": "bad host", "user": "u", "share": "s"}, {"password": "p"}, "host"),
        ("nfs", {"host": "nas.example.test", "export": "backup"}, {}, "export"),
        ("nfs", {"host": "nas.example.test", "export": "/a/../b"}, {}, "export"),
        ("nfs", {"host": "nas.example.test", "export": "/a", "uid": -1}, {}, "uid"),
        (
            "smb",
            {"host": "nas.example.test", "user": "u", "share": "a/b"},
            {"password": "p"},
            "share",
        ),
        (
            "sftp",
            {"host": "h.example.test", "user": "u", "host_keys": "ssh-ed25519 AAAA"},
            {"password": "p"},
            "host_keys",
        ),
        ("ftp", {"host": "h.example.test", "user": "u", "tls": "maybe"}, {"password": "p"}, "tls"),
        (
            "ftp",
            {"host": "h.example.test", "user": "u", "ca_pem": "nope"},
            {"password": "p"},
            "ca_pem",
        ),
        (
            "s3",
            {"bucket": "B", "provider": "Other"},
            {"access_key_id": "a", "secret_access_key": "b"},
            "bucket",
        ),
        (
            "s3",
            {"bucket": "bucket-a", "provider": "Nope"},
            {"access_key_id": "a", "secret_access_key": "b"},
            "provider",
        ),
        (
            "s3",
            {"bucket": "bucket-a", "endpoint": "ftp://x"},
            {"access_key_id": "a", "secret_access_key": "b"},
            "endpoint",
        ),
        (
            "smb",
            {"host": "nas.example.test", "user": "u", "share": "s", "extra": 1},
            {"password": "p"},
            "extra",
        ),
    ],
)
def test_invalid_params_name_the_field_without_values(
    kind: str, params: dict[str, object], secrets: dict[str, str], field: str
) -> None:
    with pytest.raises(DestinationError) as err:
        kinds.validate(kind, "ferryway", params, secrets)
    assert err.value.status == 422
    assert field in str(err.value)
    for value in params.values():
        if isinstance(value, str) and len(value) > 3:
            assert value not in str(err.value)


@pytest.mark.parametrize(
    ("kind", "secrets"),
    [
        ("smb", {}),
        ("sftp", {}),
        ("ftp", {}),
        ("s3", {"access_key_id": "a"}),
    ],
)
def test_missing_secrets(kind: str, secrets: dict[str, str]) -> None:
    params = {
        "smb": {"host": "nas.example.test", "user": "u", "share": "s"},
        "sftp": {"host": "nas.example.test", "user": "u"},
        "ftp": {"host": "nas.example.test", "user": "u"},
        "s3": {"bucket": "bucket-a"},
    }[kind]
    with pytest.raises(DestinationError, match="missing secret"):
        kinds.validate(kind, "ferryway", params, secrets)


@pytest.mark.parametrize(
    ("kind", "root", "ok"),
    [
        ("local", "ferryway", "ferryway"),
        ("local", "a/b-c/d_e.f", "a/b-c/d_e.f"),
        ("local", "/abs", None),
        ("sftp", "/srv/backup", "/srv/backup"),
        ("local", "../up", None),
        ("local", "a/./b", None),
        ("local", "", None),
        ("local", "with space", None),
    ],
)
def test_root(kind: str, root: str, ok: str | None) -> None:
    if ok is None:
        with pytest.raises(DestinationError):
            kinds.validate_root(kind, root)
    else:
        assert kinds.validate_root(kind, root) == ok


def test_host_key_fingerprint() -> None:
    key, fp = kinds.parse_host_key(fake_tools.HOST_KEY + " comment@example.test")
    assert key == fake_tools.HOST_KEY
    assert fp.startswith("SHA256:") and "=" not in fp
    with pytest.raises(ValueError):
        kinds.parse_host_key("ssh-rsa " + fake_tools.HOST_KEY.split()[1])  # type mismatch


def test_safe_error_redacts_and_clips() -> None:
    obscured = obscure.obscure(PASSWORD)
    result = rclone.Result(
        1,
        b"",
        f"2026/12/10 10:00:00 NOTICE : x\n2026/12/10 10:00:01 ERROR : login {PASSWORD} {obscured}"
        + "y" * 500
        + "\n",
    )
    message = rclone.safe_error(result, [PASSWORD, obscured])
    assert PASSWORD not in message and obscured not in message
    assert message.startswith("ERROR : login *** ***")
    assert len(message) <= rclone.MAX_MESSAGE
    assert rclone.safe_error(rclone.Result(-1, b"", "", timed_out=True), []).startswith("no answer")


def test_settings_repr_hides_secrets() -> None:
    s = kinds.validate(
        "smb",
        "ferryway",
        {"host": "nas.example.test", "user": "u", "share": "s"},
        {"password": PASSWORD},
    )
    assert PASSWORD not in repr(s)


D = "0193a5c0-0000-7000-8000-00000000000d"
R = "0193a5c0-0000-7000-8000-00000000000a"
H = "ab" * 32


@pytest.mark.parametrize(
    ("uri", "ok"),
    [
        (f"/repo/{D}/{R}/config", True),
        (f"/repo/{D}/{R}/data/", True),
        (f"/repo/{D}/{R}/data/{H}", True),
        (f"/repo/{D}/{R}/locks/{H}", True),
        (f"/repo/{D}/{R}/", False),
        (f"/repo/{D}/{R}/?create=true", False),
        (f"/repo/{D}/{R}/config?x=1", False),
        (f"/repo/{D}/{R}/../{R}/config", False),
        (f"/repo/{D}/{R}/%2e%2e/config", False),
        (f"/repo/{D}/{R}/data/../../catalog/config", False),
        (f"/repo/{D}/{R}//config", False),
        (f"/repo/{D}/{R}/data/{H[:-2]}", False),
        (f"/repo/{D}/{R}/catalog/config", False),
        (f"/repo/{D.upper()}/{R}/config", False),
        (f"/repo/{D}/config", False),
        ("", False),
    ],
)
def test_path_shape(uri: str, ok: bool) -> None:
    assert (authz.parse(uri) is not None) is ok


@pytest.mark.parametrize(
    ("mode", "method", "path", "ok"),
    [
        ("write", "GET", f"data/{H}", True),
        ("write", "HEAD", "config", True),
        ("write", "POST", f"data/{H}", True),
        ("write", "POST", "config", False),
        ("write", "POST", "data/", False),
        ("write", "DELETE", f"locks/{H}", True),
        ("write", "DELETE", f"snapshots/{H}", False),
        ("write", "DELETE", f"data/{H}", False),
        ("write", "PUT", f"data/{H}", False),
        ("read", "GET", f"data/{H}", True),
        ("read", "HEAD", f"keys/{H}", True),
        ("read", "POST", f"locks/{H}", False),
        ("read", "DELETE", f"locks/{H}", False),
    ],
)
def test_method_table(mode: str, method: str, path: str, ok: bool) -> None:
    target = authz.parse(f"/repo/{D}/{R}/{path}")
    assert target is not None
    assert authz.method_allowed(mode, method, target) is ok


def test_ca_is_written_for_s3_and_ftps(tmp_path: object) -> None:
    from pathlib import Path

    from tests.destinations_fixtures import ca_pem

    base = Path(str(tmp_path))
    tools = rclone.Tools(base / "rclone", base / "restic", base / "sock", base / "cache")
    s = kinds.validate(
        "s3",
        "ferryway",
        {"bucket": "bucket-a", "ca_pem": ca_pem()},
        {"access_key_id": "a", "secret_access_key": "b"},
    )
    with rclone.remote(tools, s) as r:
        ca = Path(r.env["RCLONE_CA_CERT"])
        assert ca.read_text().startswith(CA_PEM_HEADER)
    assert not ca.exists()


def test_a_cancelled_run_reaps_its_child() -> None:
    """A run cancelled at shutdown (a free-space read, a repository command) kills its child
    and waits for it: no process is left running and no pipe open (ResourceWarning)."""

    async def go() -> None:
        task = asyncio.create_task(
            rclone.run(Path("/bin/sleep"), ["30"], {"PATH": "/usr/bin:/bin"}, timeout=60)
        )
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    gc.collect()


def test_a_cancelled_restic_command_reaps_its_child(tmp_path: Path) -> None:
    program = tmp_path / "restic"
    program.write_text("#!/bin/sh\nexec sleep 30\n")
    program.chmod(0o755)
    restic = ResticProcess("local:/nowhere", {"RESTIC_PASSWORD": "x"}, program=str(program))

    async def go() -> None:
        task = asyncio.create_task(restic.snapshots([]))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    gc.collect()


def test_a_folder_without_a_volume_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copies in the container's own filesystem would go away with the next update."""
    marker = tmp_path / "dockerenv"
    marker.touch()
    folder = tmp_path / "srv" / "backup"
    mounts: set[str] = {"/"}
    monkeypatch.setattr(probe.os.path, "ismount", lambda p: str(p) in mounts)
    assert probe.inside_container(folder, marker)
    assert not probe.inside_container(folder, tmp_path / "no-container")
    mounts.add(str(tmp_path / "srv"))
    assert not probe.inside_container(folder, marker)
