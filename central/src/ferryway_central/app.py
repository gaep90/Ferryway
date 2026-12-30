"""FastAPI application factory and startup sequence.

Startup (lifespan): check that no other central holds the instance lease (read only) ->
migrate the schema (SQLite copied first) -> load the master key, or enter setup mode when it
does not exist yet -> take the single-instance lease -> purge expired rows (then hourly) ->
mark every node disconnected -> load or create the internal proxy secret -> write the
agent port certificate files (then hourly) -> start the rclone process of every enabled
destination (stage 5) -> start the node monitor -> mark operations left
open by a previous run as ``unknown`` (backups: sent or running ones; stage 6), start the
operation sweepers (fast reads and backups), the Portainer matching (every 5 minutes), the
alert worker (deliveries and alert checks; stage 7), the backups of Portainer's configuration (phase
2; a missed one runs now) and the backup rounds (stage 8; after the
operations are recovered: interrupted runs, pending pings and hooks, missed runs). While setup
is not completed a new setup code is generated and logged once at WARNING. Shutdown first
closes the backup rounds (the tick in progress ends), then closes the agent channels, stops the
operation and Portainer tasks, lets the node monitor and the alert worker finish their current
run, cancels the background tasks and releases the lease.

The application serves the UI and ``/api/v1`` (port 8080). The agent endpoints are a separate
application (:mod:`ferryway_central.agent_api`, port 8081) available as
``app.state.agent_app``; both share the runtime built here.

A SQLite database and its ``-wal``/``-shm`` files are kept at mode 0600 (it holds password and
token hashes), whatever the umask or the existing data directory.

When ``web_dir`` is set the built web interface is served too: files as they are, any other
path outside ``/api/`` gets ``index.html`` (client-side routes).
"""

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import update
from sqlalchemy.engine import make_url
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from ferryway_central import __version__, agent_endpoint, loops, settings_store
from ferryway_central.agent_api import create_agent_app
from ferryway_central.agentupdate.service import AgentUpdateService
from ferryway_central.api import errors
from ferryway_central.api import router as api_router
from ferryway_central.auth.csrf import CsrfHeaderMiddleware
from ferryway_central.backup.service import BackupService
from ferryway_central.browse.service import CopyBrowser
from ferryway_central.channel.monitor import Monitor
from ferryway_central.config import Settings
from ferryway_central.db.engine import create_engine, create_session_factory, is_sqlite
from ferryway_central.db.migrate import upgrade_to_head
from ferryway_central.db.models import Node
from ferryway_central.destinations import recovery_link
from ferryway_central.destinations.backup_storage import DestinationStorage
from ferryway_central.destinations.supervisor import RcloneSupervisor
from ferryway_central.instance import Lease
from ferryway_central.maintenance import purge_expired, purge_loop
from ferryway_central.maintenance.service import MaintenanceService
from ferryway_central.migration.service import MigrationService, OpenMigrationCopies
from ferryway_central.moves.service import DestinationChangeService
from ferryway_central.notify import ping
from ferryway_central.notify.backup_hooks import AlertBackupHooks
from ferryway_central.notify.maintenance_hooks import AlertMaintenanceHooks
from ferryway_central.notify.migration_hooks import AlertMigrationHooks
from ferryway_central.notify.restore_hooks import AlertRestoreHooks
from ferryway_central.notify.schedule_hooks import AlertScheduleHooks
from ferryway_central.notify.worker import Notifier
from ferryway_central.operations.dispatcher import Dispatcher
from ferryway_central.portainer.backup import PortainerBackups
from ferryway_central.portainer.sync import PortainerSync
from ferryway_central.recovery import hold as recovery_hold
from ferryway_central.recovery.copier import CatalogCopier
from ferryway_central.restores.service import OpenRestoreCopies, RestoreService
from ferryway_central.restoretest.service import OpenTestCopies, RestoreTestService
from ferryway_central.runtime import Runtime
from ferryway_central.schedule import hooks as schedule_hooks
from ferryway_central.schedule.finish import FinishedRun
from ferryway_central.schedule.service import ScheduleService
from ferryway_central.seconds.service import SecondCopyService
from ferryway_central.security.keys import KeySet, load_keys
from ferryway_central.setup.code import SetupCodeGate
from ferryway_central.telemetry.service import TelemetryService
from ferryway_central.web.headers import SecurityHeadersMiddleware
from ferryway_central.web.proxy import UntrustedForwardedForWarning

log = logging.getLogger(__name__)
setup_log = logging.getLogger("ferryway_central.setup")


class StartupError(RuntimeError):
    """The central cannot start; the message says why and what to do."""


def _terminate_process() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


SQLITE_FILE_SUFFIXES = ("", "-wal", "-shm", "-journal")


def protect_sqlite_files(database_url: str) -> None:
    """Create the SQLite database file with mode 0600 if missing, and set 0600 on the existing
    database files (SQLite gives ``-wal``/``-shm`` the mode of the database file)."""
    name = make_url(database_url).database
    if not name or name == ":memory:" or name.startswith("file:"):
        return
    path = Path(name)
    if not path.exists():
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    for suffix in SQLITE_FILE_SUFFIXES:
        candidate = path.with_name(path.name + suffix)
        if candidate.exists():
            candidate.chmod(0o600)


async def start_runtime(settings: Settings) -> Runtime:
    """Run the startup sequence and return the runtime state (see module docstring)."""
    if is_sqlite(settings.database_url):
        settings.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        protect_sqlite_files(settings.database_url)
    engine = create_engine(settings.database_url)
    try:
        session_factory = create_session_factory(engine)
        lease = Lease(session_factory)
        await lease.ensure_free()
        await upgrade_to_head(engine, settings.backup_dir)
        async with session_factory() as session:
            completed = await settings_store.get(session, settings_store.SETUP_COMPLETED)
        keys = _load_keys(settings, completed=completed)
        await lease.acquire()
        await purge_expired(session_factory)
        async with session_factory.begin() as session:
            await session.execute(update(Node).values(connected=False))
    except BaseException:
        await engine.dispose()
        raise
    runtime = Runtime(settings, engine, session_factory, lease, keys, setup_completed=completed)
    if not completed:
        runtime.setup_gate, code = SetupCodeGate.generate()
        setup_log.warning("Setup code: %s", code)
    return runtime


def _catalog_after_round(catalog: CatalogCopier) -> Callable[[FinishedRun], Awaitable[None]]:
    async def hook(_done: FinishedRun) -> None:
        catalog.notify_round_finished()

    return hook


async def _recovery_hold_at_startup(runtime: Runtime) -> None:
    """Stage 11: a central held after a restore from the catalog says so in its log and keeps
    the ``recovery_hold`` alert open (raised again if it was closed by hand)."""
    try:
        async with runtime.session_factory() as session:
            held = await recovery_hold.ensure_alert(session)
            await session.commit()
    except Exception:
        log.exception("the recovery hold could not be read at startup")
        return
    if held:
        log.warning(
            "this central was rebuilt from a catalog copy: rounds, backups and clean-up stay "
            "suspended until an administrator confirms in the web interface that the old "
            "central is off"
        )


def _load_keys(settings: Settings, *, completed: bool) -> KeySet | None:
    if settings.key_file.exists():
        return load_keys(settings.key_file)
    if completed:
        raise StartupError(
            f"master key file {settings.key_file} is missing; restore it from your saved copy"
        )
    log.warning("no master key yet: starting in setup mode")
    return None


async def stop_runtime(runtime: Runtime) -> None:
    """Release the lease and close the database."""
    try:
        await runtime.lease.release()
    except Exception:
        log.exception("could not release the instance lease")
    await runtime.engine.dispose()


def create_app(
    settings: Settings | None = None,
    *,
    on_lease_lost: Callable[[], None] = _terminate_process,
) -> FastAPI:
    """Build the application. ``settings`` defaults to the environment."""
    settings = settings or Settings()

    agent_app = create_agent_app()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runtime = await start_runtime(settings)
        try:
            agent_app.state.proxy_secret = await asyncio.to_thread(
                agent_endpoint.ensure_proxy_secret, settings.agent_endpoint_dir
            )
        except OSError:
            log.exception(
                "could not create the internal proxy secret: the agent port refuses every "
                "request until the central is restarted"
            )
        try:
            await agent_endpoint.refresh(runtime)
        except Exception:
            log.exception("could not write the agent port certificate; retried every hour")
        # Specification, startup step 3: the rclone processes of the destinations.
        rclone_sup = runtime.destinations = RcloneSupervisor(runtime)
        await rclone_sup.start()
        # Stage 6 backups reach the destinations and repositories through stage 5, and raise
        # their alerts through stage 7.
        runtime.backup_storage = DestinationStorage(runtime)
        runtime.backup_alerts = AlertBackupHooks(runtime.session_factory)
        # Stage 8 rounds raise their alerts and send the heartbeat ping through stage 7.
        runtime.schedule_alerts = AlertScheduleHooks()
        runtime.round_ping = ping.round_ping
        # Stage 9 maintenance raises its alerts through stage 7.
        runtime.maintenance_alerts = AlertMaintenanceHooks()
        # Stage 10 restores raise their alerts through stage 7, and stage 9 keeps the copies
        # that started restores use.
        runtime.restore_alerts = AlertRestoreHooks(runtime.session_factory)
        runtime.copies_in_use = OpenTestCopies(OpenMigrationCopies(OpenRestoreCopies()))
        runtime.migration_alerts = AlertMigrationHooks(runtime.session_factory)
        # Stage 11: catalog copies and the recovery use the stage 5 destinations.
        recovery_link.install(settings)
        monitor = Monitor(runtime)
        ops = runtime.ops = Dispatcher(runtime)
        portainer = runtime.portainer = PortainerSync(runtime)
        portainer_backups = runtime.portainer_backups = PortainerBackups(runtime)  # phase 2
        await portainer_backups.recover()
        backups = runtime.backups = BackupService(runtime)
        await backups.recover()
        catalog = runtime.catalog = CatalogCopier(runtime)
        maintenance = runtime.maintenance = MaintenanceService(runtime)  # stage 9
        await maintenance.recover()
        # Destination changes in progress take their repository marks again before anything
        # else can reach those repositories (they keep their lock rows across the restart).
        changes = runtime.destination_changes = DestinationChangeService(runtime)
        await changes.recover()
        restores = runtime.restores = RestoreService(runtime)
        await restores.recover()
        try:  # stage 11: restores open in a restored catalog, while held (Resolved 22)
            await restores.close_inherited()
        except Exception:
            log.exception("the restores of the restored catalog could not be closed")
        migrations = runtime.migrations = MigrationService(runtime)  # phase 2
        await migrations.recover()
        try:
            await migrations.close_inherited()
        except Exception:
            log.exception("the migrations of the restored catalog could not be closed")
        restore_tests = runtime.restore_tests = RestoreTestService(runtime)  # phase 3
        await restore_tests.recover()
        telemetry = TelemetryService(runtime)
        agent_updates = runtime.agent_updates = AgentUpdateService(runtime)
        await agent_updates.recover()
        second_copies = runtime.second_copies = SecondCopyService(runtime)
        await second_copies.recover()
        runtime.copy_browser = CopyBrowser(runtime)
        recovered = await ops.recover()
        if recovered:
            log.warning(
                "%d operations were open when the central stopped: state unknown", recovered
            )
        notifier = Notifier(runtime.session_factory, lambda: runtime.keys)
        # Stage 8: interrupted runs, pending pings and hooks, missed runs; before the agent
        # port accepts connections (specification, startup steps 4 and 5).
        schedules = runtime.schedules = ScheduleService(runtime)
        # The maintenance window waits for the rounds in progress (owner decision of 10 Dec).
        runtime.rounds_gate = schedules
        # After-run hooks in order: the stage 9 retention ``forget`` of the stacks that got a
        # copy (registry hooks run first), then the stage 11 catalog copy, which then reflects
        # the forgotten copies. Registered before the startup, which runs the hooks of runs
        # closed before a restart again.
        forget_after_round = schedule_hooks.for_stacks(maintenance.after_round)
        schedule_hooks.after_run(forget_after_round)
        schedules.after_run(_catalog_after_round(catalog))
        try:
            await schedules.startup()
        except BaseException:
            schedule_hooks.remove(forget_after_round)
            raise
        await _recovery_hold_at_startup(runtime)
        app.state.runtime = runtime
        app.state.monitor = monitor
        app.state.notifier = notifier
        agent_app.state.runtime = runtime
        monitor_task = asyncio.create_task(monitor.run())
        notifier_task = asyncio.create_task(notifier.run())
        telemetry_task = asyncio.create_task(telemetry.run())
        tasks = [
            asyncio.create_task(runtime.lease.keep_alive(on_lease_lost)),
            asyncio.create_task(purge_loop(runtime.session_factory)),
            asyncio.create_task(agent_endpoint.maintain(runtime)),
            monitor_task,
            asyncio.create_task(ops.run()),
            asyncio.create_task(backups.run()),
            asyncio.create_task(portainer.run()),
            asyncio.create_task(rclone_sup.housekeeping()),
            asyncio.create_task(catalog.run()),
            notifier_task,
            asyncio.create_task(schedules.run()),
            asyncio.create_task(restores.run()),
            asyncio.create_task(migrations.run()),
            asyncio.create_task(restore_tests.run()),
            asyncio.create_task(agent_updates.run()),
            telemetry_task,
            asyncio.create_task(second_copies.run()),
            asyncio.create_task(portainer_backups.run()),
        ]
        await maintenance.start()
        await changes.start()
        # Watched by the health check (any of them ended means a stuck service).
        app.state.background_tasks = [*tasks, *maintenance.tasks]
        portainer.trigger()
        try:
            yield
        finally:
            agent_app.state.runtime = None
            agent_app.state.proxy_secret = None
            # The monitor and notifier loops end at their next pause while the services below
            # close: the whole shutdown stays within the container's stop grace period.
            monitor.stop.set()
            notifier.stop.set()
            telemetry.stop.set()
            # First: the tick in progress ends before the services it calls stop.
            await schedules.close()
            schedule_hooks.remove(forget_after_round)
            await runtime.channels.close_all()
            await ops.close()
            await backups.close()
            await restores.close()
            await migrations.close()
            await restore_tests.close()
            await agent_updates.close()
            await second_copies.close()
            await portainer_backups.close()
            await portainer.close()
            await rclone_sup.close()
            await catalog.close()
            await changes.close()
            # Loops holding database sessions end between runs instead of being cancelled;
            # a maintenance job in progress gets the same wait, at the same time.
            await asyncio.gather(
                maintenance.close(),
                loops.stop_task(monitor.stop, monitor_task),
                loops.stop_task(notifier.stop, notifier_task),
                loops.stop_task(telemetry.stop, telemetry_task),
            )
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await stop_runtime(runtime)

    app = FastAPI(
        title="Ferryway", version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan
    )
    app.state.agent_app = agent_app
    app.add_middleware(CsrfHeaderMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)  # also covers CSRF refusals
    # Every layer sees the client address reported by a trusted proxy.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=settings.trusted_proxies)
    # Outermost: sees the real peer, to warn about a proxy missing from the trusted list.
    app.add_middleware(UntrustedForwardedForWarning, trusted_proxies=settings.trusted_proxies)
    errors.install(app)
    app.include_router(api_router)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/v1/version")
    async def version() -> dict[str, str]:
        return {"version": __version__}

    if settings.web_dir is not None:
        _serve_web(app, settings.web_dir)
    return app


def _serve_web(app: FastAPI, web_dir: Path) -> None:
    root = web_dir.resolve()
    index = root / "index.html"
    if not index.is_file():
        raise StartupError(f"web interface not found: {index} does not exist")

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def web(path: str) -> Response:
        if path == "api" or path.startswith("api/"):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
        candidate = (root / path).resolve()
        if path and candidate.is_relative_to(root) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
