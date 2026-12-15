"""Rebuild a central from a catalog copy ("restore an existing installation").

1. :func:`inspect` finds the newest catalog on a destination with the master key and describes
   it (date, versions, row counts, compatibility). Nothing local changes.
2. :func:`apply` fetches that catalog and checks it completely, then, in one database
   transaction: drops every table, creates the schema at the catalog's revision, inserts the
   running central's lease row, loads the rows, marks setup completed, sets the recovery hold
   (:mod:`.hold`: rounds, backups, forget/prune and catalog copies wait until an administrator
   confirms that the old central is off), upgrades to head and marks the nodes disconnected.
   A failure rolls everything back. Then it writes the master key file, loads the keys, leaves
   setup mode, audits ``catalog.restore`` in the restored database and raises the
   ``recovery_hold`` alert.
   The caller (API) then writes the agent-port certificate from the restored CA, so agents
   reconnect when the central's address is unchanged, marks open operations ``unknown`` and runs
   the comparison with the repositories.

A catalog whose schema revision this installation does not know (written by a newer Ferryway,
or by another line of development) is refused: Alembic ids are not ordered, so "newer" means
"unknown here". Error messages never contain the key, passwords or catalog content.
"""

import logging
from dataclasses import dataclass
from typing import Any

from alembic import command
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import Column, MetaData, Table, insert, inspect, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from ferryway_central import audit, clock, settings_store
from ferryway_central.db.migrate import alembic_config
from ferryway_central.db.models import Base
from ferryway_central.recovery import catalog_format, copier, hold, locations
from ferryway_central.recovery.catalog_format import Catalog, CatalogError
from ferryway_central.recovery.locations import DestinationAccess, LocationError
from ferryway_central.recovery.restic import (
    RepositoryNotFoundError,
    Restic,
    ResticError,
    ResticUnavailableError,
    Snapshot,
    WrongPasswordError,
)
from ferryway_central.runtime import Runtime
from ferryway_central.security import keys, pki
from ferryway_central.security.crypto import DecryptionError
from ferryway_central.setup import wizard

log = logging.getLogger(__name__)

SNAPSHOT_PATH = "/" + catalog_format.FILENAME


class RecoveryError(wizard.WizardError):
    """A restore request was refused; the message is safe to show. Subclass of the wizard
    error so the API answers it like the other wizard steps."""


def _error_from(err: Exception) -> RecoveryError:
    if isinstance(err, RecoveryError):
        return err
    if isinstance(err, RepositoryNotFoundError):
        return RecoveryError(
            "no catalog copy was found at this destination; check the folder and the root",
            status=404,
            code="catalog_not_found",
        )
    if isinstance(err, WrongPasswordError):
        return RecoveryError(
            "the master key does not open the catalog at this destination",
            status=422,
            code="master_key_wrong",
        )
    if isinstance(err, ResticUnavailableError):
        return RecoveryError(str(err), status=500, code="restic_unavailable")
    if isinstance(err, ResticError):
        return RecoveryError(
            f"the destination cannot be read: {err}", status=502, code="destination_unreachable"
        )
    if isinstance(err, LocationError):
        return RecoveryError(str(err), status=422, code=err.code)
    if isinstance(err, CatalogError):
        return RecoveryError(str(err), status=422, code=err.code)
    raise err


def parse_key(text: str) -> keys.KeySet:
    try:
        return keys.KeySet(keys.parse_master_key(text))
    except keys.MasterKeyError:
        raise RecoveryError(
            "this is not a valid master key: 52 letters and digits in 13 groups of 4",
            status=422,
            code="master_key_invalid",
        ) from None


def revision_known(revision: str) -> bool:
    """Exactly one of this installation's revision ids (no prefix, no symbol such as
    ``head``)."""
    script = ScriptDirectory.from_config(alembic_config())
    return any(s.revision == revision for s in script.walk_revisions())


def check_compatible(catalog: Catalog) -> None:
    if not revision_known(catalog.schema_revision):
        raise RecoveryError(
            f"the catalog was written by a newer Ferryway (database schema "
            f"{catalog.schema_revision}, Ferryway {catalog.ferryway_version or 'unknown'}); "
            "install that version or a newer one, then restore again",
            status=422,
            code="catalog_too_new",
        )


@dataclass(frozen=True)
class CatalogInfo:
    snapshot_id: str
    created_at: str
    snapshot_time: str
    schema_revision: str
    ferryway_version: str
    format_version: int
    counts: dict[str, int]
    versions: int
    compatible: bool
    reason: str | None


async def _open(
    access: DestinationAccess, keyset: keys.KeySet, binary: str | None
) -> tuple[Restic, list[Snapshot]]:
    try:
        location = locations.catalog_location(access)
        restic = Restic(location, keyset.catalog_password(), binary=binary)
        snaps = copier.newest_first(await restic.snapshots(copier.TAG))
    except (ResticError, LocationError) as err:
        raise _error_from(err) from None
    if not snaps:
        raise _error_from(RepositoryNotFoundError("empty", exit_code=None))
    return restic, snaps


async def _fetch(restic: Restic, snapshot: Snapshot) -> Catalog:
    try:
        data = await restic.dump(snapshot.id, SNAPSHOT_PATH)
        return catalog_format.decode(data)
    except (ResticError, CatalogError) as err:
        raise _error_from(err) from None


async def inspect_catalog(
    access: DestinationAccess, master_key: str, *, binary: str | None = None
) -> CatalogInfo:
    """Describe the newest catalog copy on ``access``."""
    keyset = parse_key(master_key)
    restic, snaps = await _open(access, keyset, binary)
    newest = snaps[0]
    catalog = await _fetch(restic, newest)
    reason: str | None = None
    try:
        check_compatible(catalog)
    except RecoveryError as err:
        reason = err.code
    return CatalogInfo(
        snapshot_id=newest.id,
        created_at=catalog.created_at.isoformat(),
        snapshot_time=newest.time.isoformat(),
        schema_revision=catalog.schema_revision,
        ferryway_version=catalog.ferryway_version,
        format_version=catalog.format_version,
        counts=catalog.counts(),
        versions=len(snaps),
        compatible=reason is None,
        reason=reason,
    )


# --- rebuild -------------------------------------------------------------------------------


def _rebuild(conn: Connection, catalog: Catalog, holder: Any, snapshot_id: str) -> None:
    now = clock.utcnow()
    existing = MetaData()
    existing.reflect(conn)
    existing.drop_all(conn)
    cfg = alembic_config()
    cfg.attributes["connection"] = conn
    command.upgrade(cfg, catalog.schema_revision)
    lease = Base.metadata.tables["instance_lease"]
    conn.execute(insert(lease).values(id=1, holder=holder, heartbeat_at=now))
    catalog_format.load_tables(conn, catalog)
    settings = Table(
        "settings",
        MetaData(),
        Column("key", catalog_format.TYPES["str"]),
        Column("value", catalog_format.TYPES["json"]),
        Column("updated_at", catalog_format.TYPES["datetime"]),
    )
    completed = settings_store.SETUP_COMPLETED
    conn.execute(
        insert(settings).values(key=completed.key, value=completed.dump(True), updated_at=now)
    )
    # In the same transaction: a central that stops right after the restore starts held.
    held = hold.initial_value(
        snapshot_id=snapshot_id, catalog_created_at=catalog.created_at, now=now
    )
    conn.execute(insert(settings).values(key=hold.HOLD.key, value=held, updated_at=now))
    command.upgrade(cfg, "head")
    if inspect(conn).has_table("nodes"):
        conn.execute(update(Base.metadata.tables["nodes"]).values(connected=False))


@dataclass(frozen=True)
class Restored:
    catalog: Catalog
    snapshot: Snapshot
    keyset: keys.KeySet
    ca_fingerprint: str | None


async def apply(
    runtime: Runtime,
    access: DestinationAccess,
    master_key: str,
    snapshot_id: str,
    *,
    ip: str | None,
    binary: str | None = None,
) -> Restored:
    """Rebuild the database from the catalog snapshot ``snapshot_id`` (see the module
    docstring). Only while setup is not completed; the caller holds the wizard lock."""
    if runtime.setup_completed:
        raise RecoveryError("setup already completed", code="setup_completed")
    keyset = parse_key(master_key)
    key_file = runtime.settings.key_file
    if key_file.exists():
        try:
            current = keys.read_master_key_file(key_file)
        except keys.MasterKeyError:
            current = None
        if current != keyset.master:
            raise RecoveryError(
                f"this wizard already generated another master key ({key_file}); delete that "
                "file and restart the central, then restore with the key you saved",
                code="master_key_exists",
            )
    restic, snaps = await _open(access, keyset, binary)
    snapshot = next((s for s in snaps if s.id == snapshot_id), None)
    if snapshot is None:
        raise RecoveryError(
            "that catalog version is no longer at the destination; look for the newest again",
            status=404,
            code="snapshot_gone",
        )
    catalog = await _fetch(restic, snapshot)
    check_compatible(catalog)

    created_key = False
    if not key_file.exists():
        keys.write_master_key_file(key_file, keyset.master)
        created_key = True
    try:
        async with runtime.engine.begin() as conn:
            await conn.run_sync(_rebuild, catalog, runtime.lease.holder, snapshot.id)
    except (SQLAlchemyError, CatalogError, CommandError) as err:
        if created_key:
            key_file.unlink(missing_ok=True)
        log.warning("restore from the catalog failed: %s", type(err).__name__)
        if isinstance(err, CatalogError):
            raise _error_from(err) from None
        raise RecoveryError(
            "the catalog could not be loaded into the database; nothing was changed",
            status=422,
            code="catalog_invalid",
        ) from None
    except BaseException:
        if created_key:
            key_file.unlink(missing_ok=True)
        raise

    # The database is restored: from here on nothing may turn the answer into an error (the
    # setup code is gone with setup mode). Each step logs its own failure.
    runtime.set_keys(keyset)
    runtime.finish_setup()
    try:
        wizard.drop_setup_key(runtime.settings)
    except Exception:
        log.exception("the temporary setup key could not be removed")
    fingerprint: str | None = None
    try:
        async with runtime.session_factory() as session:
            ca = await pki.load_ca(session, keyset.db_secrets)
            fingerprint = pki.fingerprint(ca.cert) if ca is not None else None
    except DecryptionError:
        log.error("the restored certificate authority cannot be decrypted")
    except Exception:
        log.exception("the restored certificate authority cannot be read")
    try:
        async with runtime.session_factory() as session:
            await audit.record(
                session,
                action="catalog.restore",
                ip=ip,
                target=f"snapshot:{snapshot.id[:16]}",
                detail={
                    "schema_revision": catalog.schema_revision,
                    "catalog_created_at": catalog.created_at.isoformat(),
                    "ferryway_version": catalog.ferryway_version,
                },
            )
            await session.commit()
    except Exception:
        log.exception("the restore could not be written to the audit log")
    try:
        async with runtime.session_factory() as session:
            await hold.ensure_alert(session)
            await session.commit()
    except Exception:  # raised again at the next start while the hold lasts
        log.exception("the recovery hold alert could not be raised")
    log.info(
        "installation restored from the catalog of %s (schema %s)",
        catalog.created_at.isoformat(),
        catalog.schema_revision,
    )
    return Restored(catalog, snapshot, keyset, fingerprint)
