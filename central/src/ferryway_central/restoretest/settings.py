"""Settings of the restore test (typed key/value, :mod:`ferryway_central.settings_store`)."""

from typing import Annotated
from uuid import UUID

from pydantic import Field

from ferryway_central.settings_store import SettingDef

INTERVAL_MIN_DAYS = 7
"""The maintenance window, when tests start, opens once a week."""
INTERVAL_MAX_DAYS = 365

ENABLED = SettingDef[bool]("restore_test.enabled", bool, True)

INTERVAL_DAYS = SettingDef[int](
    "restore_test.interval_days",
    Annotated[int, Field(ge=INTERVAL_MIN_DAYS, le=INTERVAL_MAX_DAYS)],
    30,
)

NODE_ID = SettingDef[UUID | None]("restore_test.node_id", UUID | None, None)
"""The test node; None: each test runs on the node of its stack (owner decision of 28 Dec)."""
