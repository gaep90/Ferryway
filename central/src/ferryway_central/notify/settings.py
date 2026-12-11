"""Alert settings (stored with :mod:`ferryway_central.settings_store`)."""

from typing import Annotated

from pydantic import Field

from ferryway_central.settings_store import SettingDef

WebUrl = Annotated[str, Field(max_length=512, pattern=r"^https?://[^\s/?#@]+(/[^\s?#]*)?$")]

WEB_URL = SettingDef[str | None]("alerts.web_url", WebUrl | None, None)
"""Public address of the web interface, used for links in messages (none: no links)."""

RETENTION_DAYS = SettingDef[int]("alerts.retention_days", Annotated[int, Field(ge=7, le=3650)], 90)
"""Closed alerts older than this are purged with their deliveries and read marks
(specification: read alerts 90 days, configurable)."""
