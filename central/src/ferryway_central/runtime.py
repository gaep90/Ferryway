"""Process-wide state built at startup and stored as ``app.state.runtime``."""

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.auth.ratelimit import (
    LOGIN_GLOBAL_MAX_FAILURES,
    LOGIN_MAX_FAILURES,
    LOGIN_WINDOW,
    FailureLimiter,
)
from ferryway_central.backup.alerting import BackupAlerts, LogAlerts
from ferryway_central.backup.storage import BackupStorage, UnavailableStorage
from ferryway_central.channel.registry import ChannelHub
from ferryway_central.config import Settings
from ferryway_central.instance import Lease
from ferryway_central.maintenance.hooks import (
    CopiesInUse,
    LogMaintenanceAlerts,
    MaintenanceAlerts,
    NoCopiesInUse,
    NoRounds,
    RoundsGate,
)
from ferryway_central.migration.alerting import LogMigrationAlerts, MigrationAlerts
from ferryway_central.recovery.hold import RecoveryHold, SettingHold
from ferryway_central.restores.alerting import LogRestoreAlerts, RestoreAlerts
from ferryway_central.schedule.alerting import (
    LogScheduleAlerts,
    RoundPinger,
    ScheduleAlerts,
    unwired_ping,
)
from ferryway_central.security.keys import KeySet
from ferryway_central.setup.code import SetupCodeGate

if TYPE_CHECKING:
    from ferryway_central.agentupdate.service import AgentUpdateService
    from ferryway_central.backup.service import BackupService
    from ferryway_central.browse.service import CopyBrowser
    from ferryway_central.destinations.supervisor import RcloneSupervisor
    from ferryway_central.maintenance.restic import ResticAccess
    from ferryway_central.maintenance.service import MaintenanceService
    from ferryway_central.migration.service import MigrationService
    from ferryway_central.moves.service import DestinationChangeService
    from ferryway_central.operations.dispatcher import Dispatcher
    from ferryway_central.portainer.backup import PortainerBackups
    from ferryway_central.portainer.sync import PortainerSync
    from ferryway_central.recovery.copier import CatalogCopier
    from ferryway_central.restores.service import RestoreService
    from ferryway_central.restoretest.service import RestoreTestService
    from ferryway_central.schedule.service import ScheduleService
    from ferryway_central.seconds.service import SecondCopyService

ENROLL_MAX_PER_CLIENT = 10
ENROLL_WINDOW = timedelta(minutes=1)
"""Enrolment requests allowed per client address per minute. There is deliberately no total
limit: on this unauthenticated port a few addresses could otherwise keep every enrolment
refused until the tokens expire."""


@dataclass
class Runtime:
    """``keys`` is None until the master key exists (setup wizard step 4 sets it with
    :meth:`set_keys` after writing the key file). ``setup_gate`` holds the setup code while
    setup is not completed. ``login_limiter`` counts failed logins per client and in total."""

    settings: Settings = field(repr=False)
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    lease: Lease = field(repr=False)
    keys: KeySet | None = field(default=None, repr=False)
    setup_completed: bool = False
    setup_gate: SetupCodeGate | None = field(default=None, repr=False)
    setup_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    login_limiter: FailureLimiter = field(
        default_factory=lambda: FailureLimiter(
            LOGIN_MAX_FAILURES,
            LOGIN_WINDOW,
            global_max=LOGIN_GLOBAL_MAX_FAILURES,
            name="failed sign-ins",
        ),
        repr=False,
    )
    channels: ChannelHub = field(default_factory=ChannelHub, repr=False)
    proxy_reload_pending: bool = False
    """A reload of the internal proxy failed; :mod:`ferryway_central.agent_endpoint` retries."""
    enroll_limiter: FailureLimiter = field(
        default_factory=lambda: FailureLimiter(
            ENROLL_MAX_PER_CLIENT,
            ENROLL_WINDOW,
            name="enrolment requests",
        ),
        repr=False,
    )

    ops: "Dispatcher | None" = field(default=None, repr=False)
    """Fast reads sent to agents (stage 4); set by the application lifespan."""
    portainer: "PortainerSync | None" = field(default=None, repr=False)
    """Portainer environment and stack matching (stage 4); set by the application lifespan."""
    portainer_backups: "PortainerBackups | None" = field(default=None, repr=False)
    """Backups of Portainer's configuration (phase 2); set by the application lifespan."""
    destinations: "RcloneSupervisor | None" = field(default=None, repr=False)
    """rclone processes of the destinations (stage 5); set by the application lifespan."""
    backups: "BackupService | None" = field(default=None, repr=False)
    """Backup operations (stage 6); set by the application lifespan."""
    backup_storage: BackupStorage = field(default_factory=UnavailableStorage, repr=False)
    """Destinations and repositories as the backup sees them (stage 5 adapter goes here)."""
    backup_alerts: BackupAlerts = field(default_factory=LogAlerts, repr=False)
    """Alert hooks of the backup; the application sets the stage 7 adapter
    (:class:`ferryway_central.notify.backup_hooks.AlertBackupHooks`)."""
    catalog: "CatalogCopier | None" = field(default=None, repr=False)
    """Catalog copies (stage 11); set by the application lifespan."""
    schedules: "ScheduleService | None" = field(default=None, repr=False)
    """Backup rounds (stage 8): scheduler, runs; set by the application lifespan."""
    schedule_alerts: ScheduleAlerts = field(default_factory=LogScheduleAlerts, repr=False)
    """Alert hooks of the rounds; the application sets the stage 7 adapter
    (:class:`ferryway_central.notify.schedule_hooks.AlertScheduleHooks`)."""
    round_ping: RoundPinger = field(default=unwired_ping, repr=False)
    """Heartbeat ping sender of the rounds; the application sets the stage 7 sender
    (:func:`ferryway_central.notify.ping.round_ping`)."""
    recovery_hold: RecoveryHold = field(default_factory=SettingHold, repr=False)
    """Recovery hold (stage 11, :mod:`ferryway_central.recovery.hold`): after a restore from
    the catalog, rounds, backups, forget/prune, checks and catalog copies wait for an
    administrator's confirmation that the old central is off."""
    maintenance: "MaintenanceService | None" = field(default=None, repr=False)
    """Retention, prune, integrity check, maintenance window (stage 9); set by the lifespan."""
    maintenance_access: "ResticAccess | None" = field(default=None, repr=False)
    """How maintenance reaches repositories; None is the stage 5 / stage 11 default."""
    maintenance_alerts: MaintenanceAlerts = field(default_factory=LogMaintenanceAlerts, repr=False)
    """Alert hooks of the maintenance (stage 7 adapter goes here)."""
    rounds_gate: RoundsGate = field(default_factory=NoRounds, repr=False)
    """Rounds in progress (stage 8 ``ScheduleService`` adapter goes here)."""
    copies_in_use: CopiesInUse = field(default_factory=NoCopiesInUse, repr=False)
    """Copies held by started restores (stage 10 ``restores.open_copies`` adapter goes here)."""
    restores: "RestoreService | None" = field(default=None, repr=False)
    """Restores (stage 10); set by the application lifespan."""
    restore_tests: "RestoreTestService | None" = field(default=None, repr=False)
    agent_updates: "AgentUpdateService | None" = field(default=None, repr=False)
    second_copies: "SecondCopyService | None" = field(default=None, repr=False)
    copy_browser: "CopyBrowser | None" = field(default=None, repr=False)
    """Automatic restore tests (phase 3); set by the application lifespan."""
    restore_alerts: RestoreAlerts = field(default_factory=LogRestoreAlerts, repr=False)
    """Alert hooks of the restore (stage 7 adapter goes here)."""
    destination_changes: "DestinationChangeService | None" = field(default=None, repr=False)
    """Destination changes of stacks with copies (owner decision of 11 Dec); set by the
    lifespan."""

    migrations: "MigrationService | None" = field(default=None, repr=False)
    """Migrations of stacks between nodes (phase 2); set by the application lifespan."""
    migration_alerts: MigrationAlerts = field(default_factory=LogMigrationAlerts, repr=False)
    """Alert hooks of the migration (stage 7 adapter goes here)."""

    def set_keys(self, keys: KeySet) -> None:
        self.keys = keys

    def finish_setup(self) -> None:
        """Leave setup mode: the setup code stops working."""
        self.setup_completed = True
        if self.setup_gate is not None:
            self.setup_gate.invalidate()
        self.setup_gate = None
