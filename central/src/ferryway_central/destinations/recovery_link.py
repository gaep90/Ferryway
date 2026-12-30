"""Stage 5 destinations for the catalog copy and the recovery (stage 11).

:func:`install` is called by the application at startup:

- the stage 5 kinds reached through rclone (``nfs``, ``smb``, ``sftp``, ``ftp``, ``s3``) are registered
  as recovery destination kinds; ``local`` keeps the recovery's own kind (the same folder:
  ``<path>/<root>``). restic reaches ``rclone:DEST:<root>/<folder>`` and starts ``rclone serve
  restic --stdio`` itself (full access, as for the central's maintenance), the destination
  settings in the child environment only;
- the catalog targets are the enabled destinations, secrets decrypted in memory
  (``<root>/catalog`` on each, unreachable from the node route);
- the catalog's expected repositories are the initialised stage 5 repositories, with the data
  and metadata snapshots of the stage 6 copies.
"""

import hashlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.config import Settings as AppSettings
from ferryway_central.db.models_destinations import (
    Destination,
    DestinationKind,
    DestinationRole,
    Repository,
)
from ferryway_central.db.models_operations import LIVE_COPY_STATES, BackupCopy
from ferryway_central.destinations import kinds, rclone, store
from ferryway_central.destinations.errors import DestinationError
from ferryway_central.recovery import compare, locations
from ferryway_central.recovery.locations import DestinationAccess, LocationError
from ferryway_central.recovery.restic import RepositoryLocation
from ferryway_central.security.keys import KeySet

RCLONE_KINDS = (
    DestinationKind.NFS.value,
    DestinationKind.SMB.value,
    DestinationKind.SFTP.value,
    DestinationKind.FTP.value,
    DestinationKind.S3.value,
)


class RcloneKind:
    """A stage 5 destination kind reached through rclone."""

    def __init__(self, tools: rclone.Tools) -> None:
        self.tools = tools

    def _settings(self, access: DestinationAccess) -> kinds.Settings:
        try:
            s = kinds.validate(access.kind, access.root, access.params, access.secrets)
        except DestinationError:
            raise LocationError(
                "the destination settings are not valid for this version",
                code="destination_invalid",
            ) from None
        # As for a saved destination (stage 5): without a pinned host key rclone would
        # accept any SFTP server and send it the password or the private key.
        if s.kind == DestinationKind.SFTP and not s.params.get("host_keys"):
            raise LocationError(
                "the SFTP server's host key must be given (pinned) before connecting",
                code="host_key_required",
            )
        return s

    def _env(self, access: DestinationAccess, s: kinds.Settings) -> dict[str, str]:
        ca = s.params.get("ca_pem")
        # A named CA file is kept (a public certificate): restic starts rclone after this
        # returns. Destinations use their id, the restore wizard a name from the content.
        ca_name: Any = access.destination_id or (
            f"recovery-{hashlib.sha256(ca.encode()).hexdigest()[:16]}" if ca else None
        )
        with rclone.remote(self.tools, s, ca_name=ca_name) as r:
            env = {k: v for k, v in r.env.items() if k not in ("PATH", "HOME")}
        env["RCLONE_CONFIG"] = "notfound"
        return env

    def location(self, access: DestinationAccess, folder: str) -> RepositoryLocation:
        s = self._settings(access)
        env = self._env(access, s)
        return RepositoryLocation(
            repository=f"rclone:{kinds.remote_root(s)}/{folder}",
            label=f"{access.kind}:{access.describe()}",
            options=("-o", f"rclone.program={self.tools.rclone}"),
            env=env,
            hidden=tuple(kinds.secret_values(s, env)),
        )

    async def list_folders(self, access: DestinationAccess, folder: str) -> list[str] | None:
        s = self._settings(access)
        env = rclone.base_env() | self._env(access, s)
        result = await rclone.run(
            self.tools.rclone,
            [*rclone.ONE_SHOT_FLAGS, "lsf", "--dirs-only", f"{kinds.remote_root(s)}/{folder}"],
            env,
        )
        if result.code == rclone.EXIT_DIR_NOT_FOUND:
            return None
        if result.code != 0:
            raise LocationError(
                "the destination could not be listed: "
                + rclone.safe_error(result, kinds.secret_values(s, env)),
                code="destination_unreachable",
            )
        names = result.out.decode("utf-8", "replace").splitlines()
        return sorted(n.rstrip("/") for n in names if n.endswith("/"))


async def destinations_provider(session: AsyncSession, keys: KeySet) -> list[DestinationAccess]:
    """The enabled primary destinations, secrets decrypted (in memory only)."""
    rows = await session.scalars(
        select(Destination)
        .where(Destination.enabled.is_(True), Destination.role == DestinationRole.PRIMARY.value)
        .order_by(Destination.name)
    )
    out: list[DestinationAccess] = []
    for row in rows:
        out.append(
            DestinationAccess(
                kind=row.kind,
                params=dict(row.params),
                secrets=store.stored_secrets(keys, row),
                root=row.root,
                destination_id=str(row.id),
                label=row.name,
            )
        )
    return out


async def expected_repositories(session: AsyncSession) -> list[compare.ExpectedRepository]:
    """Initialised repositories (stage 5) with the snapshots of their copies (stage 6)."""
    snaps: dict[str, set[str]] = {}
    for repo_id, data_id, meta_id in await session.execute(
        select(
            BackupCopy.repository_id, BackupCopy.data_snapshot_id, BackupCopy.meta_snapshot_id
        ).where(BackupCopy.status.in_(LIVE_COPY_STATES))  # stage 9: live copies only
    ):
        ids = snaps.setdefault(str(repo_id), set())
        ids.add(data_id)
        if meta_id:
            ids.add(meta_id)
    out: list[compare.ExpectedRepository] = []
    for repo in await session.scalars(select(Repository).where(Repository.restic_id.is_not(None))):
        key = str(repo.id)
        out.append(
            compare.ExpectedRepository(
                key, str(repo.destination_id), frozenset(snaps.get(key, set()))
            )
        )
    return out


def install(settings: AppSettings) -> None:
    """Register the stage 5 kinds, destinations and expected repositories (idempotent)."""
    kind = RcloneKind(rclone.Tools.of(settings))
    for name in RCLONE_KINDS:
        locations.register_destination_kind(name, kind)
    locations.set_destinations_provider(destinations_provider)
    compare.unregister_expected_provider(expected_repositories)
    compare.register_expected_provider(expected_repositories)
