"""Destination kinds: validation of the plain parameters and the secrets, the rclone remote
``DEST`` built from them, and the path of the Ferryway root inside it.

Each destination becomes one rclone remote named ``DEST`` defined only by environment
variables ``RCLONE_CONFIG_DEST_<OPTION>`` (https://rclone.org/docs/#config-file; option names
from ``rclone help backend <type>``, rclone 1.76.1), never by a connection string, which would
put the password in the process command line (stage 5 check D1). Passwords of ``smb``,
``sftp`` and ``ftp`` are obscured here (:mod:`.obscure`); S3 keys are passed as they are.

Validation errors name the field and never echo a value.
"""

import base64
import hashlib
import ipaddress
import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ferryway_central.db.models_destinations import DestinationKind
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.destinations.obscure import obscure

PREFIX = "RCLONE_CONFIG_DEST_"
REMOTE = "DEST"
NFS_PROGRAM = "/usr/bin/ferryway-nfs"
"""Speaks NFS for rclone (tools/nfs), which starts it in place of ssh: nothing is mounted."""
REPOS_DIR = "repos"
CATALOG_DIR = "catalog"
DEFAULT_ROOT = "ferryway"

S3_PROVIDERS = (
    "AWS",
    "Ceph",
    "Cloudflare",
    "DigitalOcean",
    "GCS",
    "Hetzner",
    "IDrive",
    "Linode",
    "Minio",
    "Scaleway",
    "Wasabi",
    "Other",
)
"""Values of rclone's ``provider`` option offered by the form (``rclone help backend s3``,
1.76.1). Garage is ``Other`` (check D1). Only ``Minio`` (a fork) and ``Other`` (Garage) were
tested."""

_HOST_LABEL = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ENDPOINT = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(:[0-9]{1,5})?/?$")
_SSH_KEY_TYPES = (
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
)
MAX_PEM = 16384


def _host(value: str) -> str:
    value = value.strip()
    try:
        return str(ipaddress.ip_address(value.strip("[]")))
    except ValueError:
        pass
    labels = value.rstrip(".").split(".")
    if not value or len(value) > 253 or not all(_HOST_LABEL.match(label) for label in labels):
        raise ValueError("not a host name or IP address")
    return value.rstrip(".").lower()


def _plain(value: str) -> str:
    if _CONTROL.search(value):
        raise ValueError("control characters are not allowed")
    return value


def _ca(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    try:
        certs = x509.load_pem_x509_certificates(value.encode("ascii"))
    except ValueError:
        raise ValueError("not a PEM certificate") from None
    if not certs:
        raise ValueError("not a PEM certificate")
    return value.strip() + "\n"


def parse_host_key(line: str) -> tuple[str, str]:
    """``(normalized "algo base64", "SHA256:<fingerprint>")`` of one OpenSSH public key line
    (``algo base64 [comment]``); raises ``ValueError``."""
    parts = line.strip().split()
    if len(parts) < 2 or parts[0] not in _SSH_KEY_TYPES:
        raise ValueError("not an SSH public key")
    try:
        blob = base64.b64decode(parts[1], validate=True)
        (size,) = struct.unpack(">I", blob[:4])
        algo = blob[4 : 4 + size].decode("ascii")
    except (ValueError, struct.error, UnicodeDecodeError):
        raise ValueError("not an SSH public key") from None
    if algo != parts[0]:
        raise ValueError("not an SSH public key")
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return f"{parts[0]} {parts[1]}", f"SHA256:{digest}"


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @field_validator("host", check_fields=False)
    @classmethod
    def _check_host(cls, v: str) -> str:
        return _host(v)

    @field_validator("user", "domain", check_fields=False)
    @classmethod
    def _check_plain(cls, v: str | None) -> str | None:
        return v if v is None else _plain(v)

    @field_validator("ca_pem", check_fields=False)
    @classmethod
    def _check_ca(cls, v: str | None) -> str | None:
        return _ca(v)


Host = Annotated[str, Field(min_length=1, max_length=253)]
Port = Annotated[int, Field(ge=1, le=65535)]
User = Annotated[str, Field(min_length=1, max_length=128)]
Pem = Annotated[str, Field(max_length=MAX_PEM)]


class LocalParams(_Params):
    path: Annotated[str, Field(min_length=1, max_length=1024)]

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        _plain(v)
        p = PurePosixPath(v)
        if not p.is_absolute() or any(part in (".", "..") for part in v.split("/")):
            raise ValueError("an absolute path without '.' or '..' is required")
        return str(p)


class NfsParams(_Params):
    host: Host
    export: Annotated[str, Field(min_length=1, max_length=1024)]
    """The shared folder, as the server names it (``/volume1/backup``)."""
    uid: Annotated[int, Field(ge=0, le=4294967294)] | None = None
    gid: Annotated[int, Field(ge=0, le=4294967294)] | None = None
    """The user and group the server sees; the central's own when empty."""

    @field_validator("export")
    @classmethod
    def _export(cls, v: str) -> str:
        _plain(v)
        if not v.startswith("/") or any(part in (".", "..") for part in v.split("/")):
            raise ValueError("an absolute path without '.' or '..' is required")
        return v.rstrip("/") or "/"


class SmbParams(_Params):
    host: Host
    port: Port = 445
    user: User
    domain: Annotated[str, Field(max_length=128)] | None = None
    share: Annotated[str, Field(min_length=1, max_length=128)]

    @field_validator("share")
    @classmethod
    def _share(cls, v: str) -> str:
        if not _SEGMENT.match(v.replace(" ", "_")) or v in (".", ".."):
            raise ValueError("a share name without '/' is required")
        return v


class SftpParams(_Params):
    host: Host
    port: Port = 22
    user: User
    host_keys: Annotated[str, Field(max_length=4096)] | None = None
    """The pinned host key ("algo base64"), confirmed by the administrator."""

    @field_validator("host_keys")
    @classmethod
    def _keys(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return parse_host_key(v)[0]


class FtpParams(_Params):
    host: Host
    port: Port | None = None
    """Default 21, or 990 for implicit FTPS."""
    user: User
    tls: Literal["explicit", "implicit", "none"] = "explicit"
    """Explicit FTPS by default; plain FTP (``none``) sends the password and the data in clear
    (the interface warns)."""
    ca_pem: Pem | None = None
    tls12_only: bool = False
    """TLS 1.2 only (rclone ``disable_tls13``): vsftpd 3.0.5 loses uploads at random over
    TLS 1.3 (check D1b)."""


class S3Params(_Params):
    provider: Literal[S3_PROVIDERS] = "Other"  # type: ignore[valid-type]
    endpoint: Annotated[str, Field(max_length=512)] | None = None
    region: Annotated[str, Field(max_length=64)] | None = None
    bucket: Annotated[str, Field(min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9.-]+$")]
    force_path_style: bool = True
    ca_pem: Pem | None = None

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, v: str | None) -> str | None:
        if v is None or not v:
            return None
        if not _ENDPOINT.match(v):
            raise ValueError("an http:// or https:// address is required")
        return v.rstrip("/")

    @field_validator("region")
    @classmethod
    def _region(cls, v: str | None) -> str | None:
        if v is None or not v:
            return None
        if not re.match(r"^[A-Za-z0-9_-]+$", v):
            raise ValueError("letters, digits, '-' and '_' only")
        return v


Secret = Annotated[str, Field(min_length=1, max_length=1024)]


class NoSecrets(_Params):
    pass


class PasswordSecrets(_Params):
    model_config = ConfigDict(extra="forbid")  # no stripping: spaces may be part of it

    password: Secret | None = None


class SftpSecrets(_Params):
    model_config = ConfigDict(extra="forbid")

    password: Secret | None = None
    private_key: Annotated[str, Field(min_length=1, max_length=MAX_PEM)] | None = None
    """An unencrypted private key (PEM or OpenSSH format)."""

    @field_validator("private_key")
    @classmethod
    def _key(cls, v: str | None) -> str | None:
        if v is None:
            return None
        data = v.strip().encode("ascii", "replace") + b"\n"
        for load in (serialization.load_ssh_private_key, serialization.load_pem_private_key):
            try:
                load(data, password=None)
                return v.strip() + "\n"
            except (ValueError, TypeError, AttributeError):
                continue
        raise ValueError("not an unencrypted private key")


class S3Secrets(_Params):
    model_config = ConfigDict(extra="forbid")

    access_key_id: Secret | None = None
    secret_access_key: Secret | None = None


PARAMS: dict[str, type[_Params]] = {
    DestinationKind.LOCAL: LocalParams,
    DestinationKind.NFS: NfsParams,
    DestinationKind.SMB: SmbParams,
    DestinationKind.SFTP: SftpParams,
    DestinationKind.FTP: FtpParams,
    DestinationKind.S3: S3Params,
}
SECRETS: dict[str, type[_Params]] = {
    DestinationKind.LOCAL: NoSecrets,
    DestinationKind.NFS: NoSecrets,
    DestinationKind.SMB: PasswordSecrets,
    DestinationKind.SFTP: SftpSecrets,
    DestinationKind.FTP: PasswordSecrets,
    DestinationKind.S3: S3Secrets,
}
REQUIRED_SECRETS: dict[str, tuple[tuple[str, ...], ...]] = {
    DestinationKind.LOCAL: (),
    DestinationKind.NFS: (),
    DestinationKind.SMB: (("password",),),
    DestinationKind.SFTP: (("password", "private_key"),),  # one of
    DestinationKind.FTP: (("password",),),
    DestinationKind.S3: (("access_key_id",), ("secret_access_key",)),
}
SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    kind: tuple(model.model_fields) for kind, model in SECRETS.items()
}


def _invalid(prefix: str, err: ValidationError) -> DestinationError:
    fields = sorted({".".join(str(p) for p in e["loc"]) for e in err.errors()})
    return DestinationError(
        f"invalid {prefix}: {', '.join(f or prefix for f in fields)}",
        code="invalid_settings",
        status=422,
    )


def validate_root(kind: str, root: str) -> str:
    """The Ferryway folder inside the remote: relative segments of letters, digits, '.', '_'
    and '-' (absolute allowed for ``sftp`` only, where a relative path starts at the login
    directory)."""
    value = root.strip()
    absolute = value.startswith("/")
    if absolute and kind != DestinationKind.SFTP:
        absolute = False
        value = "\0"  # refused below
    segments = value.strip("/").split("/") if value.strip("/") else []
    if not segments or any(not _SEGMENT.match(s) or s in (".", "..") for s in segments):
        raise DestinationError(
            "invalid root folder: use letters, digits, '.', '_' and '-' separated by '/'",
            code="invalid_settings",
            status=422,
        )
    joined = "/".join(segments)
    if len(joined) > 255:
        raise DestinationError("root folder too long", code="invalid_settings", status=422)
    return f"/{joined}" if absolute else joined


@dataclass(frozen=True)
class Settings:
    """A validated destination form: plain parameters, secrets (clear, in memory only)."""

    kind: str
    root: str
    params: dict[str, Any]
    secrets: dict[str, str]

    def __repr__(self) -> str:
        return f"Settings(kind={self.kind!r}, root={self.root!r}, params={self.params!r})"


def validate(
    kind: str,
    root: str,
    params: Mapping[str, Any],
    secrets: Mapping[str, Any] | None,
    stored_secrets: Mapping[str, str] | None = None,
) -> Settings:
    """Validate a form. ``secrets`` holds the given values (write-only: a field left out keeps
    ``stored_secrets``); for ``sftp`` a new password replaces a stored key and the other way
    round."""
    if kind not in PARAMS:
        raise DestinationError("unknown destination kind", code="invalid_settings", status=422)
    try:
        p = PARAMS[kind].model_validate(dict(params))
    except ValidationError as err:
        raise _invalid("params", err) from None
    try:
        s = SECRETS[kind].model_validate(dict(secrets or {}))
    except ValidationError as err:
        raise _invalid("secrets", err) from None
    given = {k: v for k, v in s.model_dump().items() if v is not None}
    merged = dict(stored_secrets or {})
    if kind == DestinationKind.SFTP and given:
        merged.pop("password", None)
        merged.pop("private_key", None)
    merged.update(given)
    merged = {k: v for k, v in merged.items() if k in SECRET_FIELDS[kind]}
    for group in REQUIRED_SECRETS[kind]:
        if not any(merged.get(f) for f in group):
            raise DestinationError(
                f"missing secret: {' or '.join(group)}", code="invalid_settings", status=422
            )
    values = p.model_dump()
    if kind == DestinationKind.FTP and values.get("port") is None:
        values["port"] = 990 if values["tls"] == "implicit" else 21
    if kind == DestinationKind.FTP and values["tls"] == "none":
        values["tls12_only"] = False
        values["ca_pem"] = None
    return Settings(kind, validate_root(kind, root), values, merged)


def remote_root(s: Settings) -> str:
    """``DEST:<path>`` of the Ferryway root."""
    p = s.params
    if s.kind == DestinationKind.LOCAL:
        base = f"{p['path'].rstrip('/')}/{s.root}"
    elif s.kind == DestinationKind.SMB:
        base = f"{p['share']}/{s.root}"
    elif s.kind == DestinationKind.S3:
        base = f"{p['bucket']}/{s.root}"
    else:
        base = s.root
    return f"{REMOTE}:{base}"


def remote_repos(s: Settings) -> str:
    return f"{remote_root(s)}/{REPOS_DIR}"


def needs_ca_file(s: Settings) -> bool:
    return bool(s.params.get("ca_pem"))


def rclone_env(s: Settings, ca_file: str | None = None) -> dict[str, str]:
    """The ``RCLONE_CONFIG_DEST_*`` variables (plus ``RCLONE_CA_CERT`` when the destination has
    its own CA: pass the path where its PEM was written)."""
    p = s.params
    env: dict[str, str] = {"TYPE": s.kind}
    if s.kind == DestinationKind.NFS:
        env |= {
            "TYPE": "sftp",
            "SSH": NFS_PROGRAM,
            "SHELL_TYPE": "none",
            "KNOWN_HOSTS_FILE": "none",
            "SET_MODTIME": "false",
            "CHUNK_SIZE": "255k",
        }
    elif s.kind == DestinationKind.SMB:
        env |= {"HOST": p["host"], "PORT": str(p["port"]), "USER": p["user"]}
        if p.get("domain"):
            env["DOMAIN"] = p["domain"]
        env["PASS"] = obscure(s.secrets["password"])
    elif s.kind == DestinationKind.SFTP:
        env |= {"HOST": p["host"], "PORT": str(p["port"]), "USER": p["user"]}
        env["SHELL_TYPE"] = "none"  # no remote shell commands; about still works (D1)
        if s.secrets.get("private_key"):
            # One line with literal "\n" (rclone help backend sftp, --sftp-key-pem).
            env["KEY_PEM"] = s.secrets["private_key"].strip().replace("\n", "\\n")
        else:
            env["PASS"] = obscure(s.secrets["password"])
        if p.get("host_keys"):
            env["HOST_KEYS"] = p["host_keys"]
    elif s.kind == DestinationKind.FTP:
        env |= {"HOST": p["host"], "PORT": str(p["port"]), "USER": p["user"]}
        env["PASS"] = obscure(s.secrets["password"])
        if p["tls"] == "explicit":
            env["EXPLICIT_TLS"] = "true"
        elif p["tls"] == "implicit":
            env["TLS"] = "true"
        if p["tls"] != "none" and p.get("tls12_only"):
            env["DISABLE_TLS13"] = "true"
    elif s.kind == DestinationKind.S3:
        env["PROVIDER"] = p["provider"]
        if p.get("endpoint"):
            env["ENDPOINT"] = p["endpoint"]
        if p.get("region"):
            env["REGION"] = p["region"]
        env["ACCESS_KEY_ID"] = s.secrets["access_key_id"]
        env["SECRET_ACCESS_KEY"] = s.secrets["secret_access_key"]
        env["FORCE_PATH_STYLE"] = "true" if p.get("force_path_style") else "false"
    out = {PREFIX + k: v for k, v in env.items()}
    if s.kind == DestinationKind.NFS:
        out |= {"FERRYWAY_NFS_HOST": p["host"], "FERRYWAY_NFS_EXPORT": p["export"]}
        out |= {f"FERRYWAY_NFS_{k.upper()}": str(p[k]) for k in ("uid", "gid") if p[k] is not None}
    if ca_file and needs_ca_file(s):
        out["RCLONE_CA_CERT"] = ca_file
    return out


def secret_values(s: Settings, env: Mapping[str, str] | None = None) -> list[str]:
    """Every value that must never reach a log, an error or an API answer: the secrets and
    their obscured or one-line forms found in ``env``."""
    values = [v for v in s.secrets.values() if v]
    if env:
        for key in ("PASS", "KEY_PEM", "SECRET_ACCESS_KEY", "ACCESS_KEY_ID"):
            v = env.get(PREFIX + key)
            if v:
                values.append(v)
    out: list[str] = []
    for v in values:
        out.append(v)
        out.extend(line.strip() for line in v.splitlines() if len(line.strip()) >= 8)
    return sorted(set(out), key=len, reverse=True)


def summary(s: Settings) -> dict[str, Any]:
    """Safe description for the audit log (no secrets, no PEM)."""
    out: dict[str, Any] = {"kind": s.kind, "root": s.root}
    plain = ("host", "port", "user", "share", "export", "path", "bucket", "endpoint", "provider")
    for key in (*plain, "tls"):
        if key in s.params and s.params[key] is not None:
            out[key] = s.params[key]
    return out
