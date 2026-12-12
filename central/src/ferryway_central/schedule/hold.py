"""Recovery hold of the backup rounds (stage 8 design, Resolved 33).

Owner decision of 11 Dec: a central rebuilt from the catalog keeps the rounds (and the
maintenance) suspended until an administrator confirms that the old central is off; two
centrals stopping the same stacks at the same hour must not happen. Stage 11 owns that state
and its confirmation; the rounds only ask this hook, ``Runtime.rounds_hold``. The default is
"not held". While held, the scheduler records every run that comes due as ``skipped`` with
reason ``recovery_hold`` (audited, ``round_skipped`` alert, no heartbeat ping: the old central
may still be pinging the same monitor), and "run now" answers 409 ``recovery_hold``.
"""

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class RoundsHold(Protocol):
    async def held(self, db: AsyncSession) -> bool:
        """True while the rounds are suspended after a recovery (read in the caller's
        transaction; it must not commit)."""
        ...


class NotHeld:
    """Default until stage 11 is wired: the rounds are never held."""

    async def held(self, db: AsyncSession) -> bool:
        return False
