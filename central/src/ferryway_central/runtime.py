"""Process-wide state built at startup and stored as ``app.state.runtime``."""

import asyncio
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ferryway_central.auth.ratelimit import (
    LOGIN_GLOBAL_MAX_FAILURES,
    LOGIN_MAX_FAILURES,
    LOGIN_WINDOW,
    FailureLimiter,
)
from ferryway_central.config import Settings
from ferryway_central.instance import Lease
from ferryway_central.security.keys import KeySet
from ferryway_central.setup.code import SetupCodeGate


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

    def set_keys(self, keys: KeySet) -> None:
        self.keys = keys

    def finish_setup(self) -> None:
        """Leave setup mode: the setup code stops working."""
        self.setup_completed = True
        if self.setup_gate is not None:
            self.setup_gate.invalidate()
        self.setup_gate = None
