"""Runtime configuration read from environment variables (prefix ``FERRYWAY_``).

Only what is needed before the database is reachable lives here; everything else is a
setting stored in the database (see :mod:`ferryway_central.settings_store`).
"""

from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DRIVER_ALIASES = {
    "sqlite": "sqlite+aiosqlite",
    "postgres": "postgresql+psycopg",
    "postgresql": "postgresql+psycopg",
}


class Settings(BaseSettings):
    """Process configuration. Defaults are derived from ``data_dir``."""

    model_config = SettingsConfigDict(env_prefix="FERRYWAY_", extra="ignore")

    data_dir: Path = Path("/data")
    database_url: str = Field(default="", repr=False)  # may contain a password
    master_key_file: Path | None = None
    cookie_secure: bool = True
    listen_host: str = "0.0.0.0"  # noqa: S104 - the container publishes the port
    listen_port: int = 8080
    agent_listen_host: str = "0.0.0.0"  # noqa: S104 - reached by the internal proxy only
    agent_listen_port: int = 8081
    """Internal port of the agent endpoints (enrolment, channel). Only the internal proxy
    (Caddy) may reach it: it trusts the client identity headers the proxy sets. Never
    publish it."""
    caddy_admin_socket: Path | None = None
    """Unix socket of the internal proxy's admin API, used to reload it after the agent-port
    certificate changes. Default: ``{data_dir}/pki/agent-endpoint/caddy-admin.sock``."""
    trusted_proxies: str = "127.0.0.1,::1"
    """Comma-separated addresses or networks (CIDR) of reverse proxies whose
    ``X-Forwarded-For`` / ``X-Forwarded-Proto`` headers are believed. Client addresses (audit
    log, per-address limits) come from there; set it to the proxy's address or network."""
    agent_host: str = ""
    agent_port: int = 8443
    """Address and published port nodes use to reach this central: what the setup wizard proposes
    (an empty host: the address in the browser). The saved settings count afterwards."""
    telemetry_url: str = ""
    """Receiver of the optional telemetry (``https``); empty: it cannot be switched on."""
    web_dir: Path | None = None
    """Built web interface (``web/dist``) served by the central; None serves no pages."""
    rclone_program: Path = Path("/usr/local/bin/rclone")
    restic_program: Path = Path("/usr/bin/restic")
    rclone_socket_dir: Path = Path("/run/ferryway/rclone")
    """Unix sockets of the ``rclone serve restic`` processes, one per destination; a volume
    shared with the internal proxy (Caddy). Keep the path short: a socket path is limited to
    107 bytes."""
    restic_cache_dir: Path = Path("/cache/restic")
    """restic's cache for the central's maintenance commands (a volume of its own)."""
    metadata_dir: Path = Path("/ferryway")
    """Where the central builds the metadata tree of a copy before ``restic backup`` (stage 6).
    restic records this absolute path in the snapshot, so it is ``/ferryway`` in the container,
    on a ``tmpfs`` (the tree holds the stack definition in clear for a moment)."""

    @model_validator(mode="after")
    def _derive_defaults(self) -> "Settings":
        if not self.database_url:
            self.database_url = f"sqlite+aiosqlite:///{self.data_dir / 'ferryway.sqlite'}"
        else:
            scheme, sep, rest = self.database_url.partition("://")
            if sep and scheme in _DRIVER_ALIASES:
                self.database_url = f"{_DRIVER_ALIASES[scheme]}://{rest}"
        if self.master_key_file is None:
            self.master_key_file = self.data_dir / "master.key"
        if self.caddy_admin_socket is None:
            self.caddy_admin_socket = self.agent_endpoint_dir / "caddy-admin.sock"
        return self

    @property
    def key_file(self) -> Path:
        """Path of the master key file (always set after validation)."""
        assert self.master_key_file is not None
        return self.master_key_file

    @property
    def setup_key_file(self) -> Path:
        """Temporary key that protects the first admin's TOTP secret during the setup wizard,
        until setup finishes; deleted then."""
        return self.key_file.parent / "setup.key"

    @property
    def agent_endpoint_dir(self) -> Path:
        """Files the internal proxy needs for the agent port (server certificate and key, CA
        certificate); shared with the proxy container."""
        return self.data_dir / "pki" / "agent-endpoint"

    @property
    def backup_dir(self) -> Path:
        """Directory for automatic database copies taken before migrations."""
        return self.data_dir / "backups"
