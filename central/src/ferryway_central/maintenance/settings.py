"""Settings of stage 9 (typed key/value, :mod:`ferryway_central.settings_store`)."""

import re
from datetime import datetime
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ferryway_central.retention import MAX_COUNT, RetentionPolicy
from ferryway_central.settings_store import SettingDef

Count = Annotated[int, Field(ge=0, le=MAX_COUNT, strict=True)]
_HHMM = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class PolicyCounts(BaseModel):
    """Retention counts as stored and as the API takes them (each 0 to 1000, at least one
    above 0; the defaults are the owner decision of 1 and 10 Dec)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    keep_last: Count = 0
    daily: Count = 7
    weekly: Count = 4
    monthly: Count = 6
    yearly: Count = 0

    @model_validator(mode="after")
    def _one_above_zero(self) -> Self:
        if not any((self.keep_last, self.daily, self.weekly, self.monthly, self.yearly)):
            raise ValueError("at least one count must be above 0")
        return self

    def policy(self) -> RetentionPolicy:
        return RetentionPolicy(
            keep_last=self.keep_last,
            daily=self.daily,
            weekly=self.weekly,
            monthly=self.monthly,
            yearly=self.yearly,
        )


class WindowSetting(BaseModel):
    """The maintenance window: a day of the week (Monday is 0) and a local time ``HH:MM`` in
    the installation time zone (``general.timezone``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    weekday: Annotated[int, Field(ge=0, le=6, strict=True)] = 6
    at: str = "05:00"

    @field_validator("at")
    @classmethod
    def _hhmm(cls, value: str) -> str:
        if not _HHMM.fullmatch(value):
            raise ValueError("time must be HH:MM (00:00 to 23:59)")
        return value


RETENTION_DEFAULT = SettingDef[PolicyCounts]("retention.default", PolicyCounts, PolicyCounts())
"""The installation default retention, used by every stack without a policy of its own."""

WINDOW = SettingDef[WindowSetting]("maintenance.window", WindowSetting, WindowSetting())
"""Sunday 05:00 in the installation time zone (owner decision of 10 Dec)."""

CHECKED_UNTIL = SettingDef[datetime | None]("maintenance.checked_until", datetime | None, None)
"""UTC instant up to which windows were looked at (``check_runs`` start). None until the first
tick, which sets it to that tick's time (no window from before is reported)."""

PARALLEL = SettingDef[int]("maintenance.parallel", Annotated[int, Field(ge=1, le=4)], 1)
"""Heavy-lane workers (window jobs, manual prune and check)."""

CHECK_SUBSETS = SettingDef[int]("maintenance.check_subsets", Annotated[int, Field(ge=1, le=52)], 8)
"""Weeks for a full read of each repository (``--read-data-subset=n/<this>``). A change resets
every cycle."""

PASS_DEADLINE_HOURS = SettingDef[int](
    "maintenance.pass_deadline_hours", Annotated[int, Field(ge=1, le=168)], 24
)
"""No new repository job of a pass starts after this many hours."""

CHECK_TIMEOUT_HOURS = SettingDef[int](
    "maintenance.check_timeout_hours", Annotated[int, Field(ge=1, le=72)], 12
)
PRUNE_TIMEOUT_HOURS = SettingDef[int](
    "maintenance.prune_timeout_hours", Annotated[int, Field(ge=1, le=72)], 6
)
FORGET_RETRY_MINUTES = SettingDef[int](
    "maintenance.forget_retry_minutes", Annotated[int, Field(ge=1, le=60)], 10
)
"""Quick-lane retry while the repository is busy (for up to 6 hours)."""
