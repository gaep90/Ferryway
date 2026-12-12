"""Message texts for external channels, in every language of the web interface.

``catalog.json`` is generated from the web catalogs (``alerts.events``, ``alerts.severities``,
``alerts.message`` of ``web/src/i18n/locales/*.ts``; ``reasons.backup`` from ``activity.reasons``
and ``reasons.catalog`` from ``alerts.catalogReasons``) by ``./dev alerts-catalog``: the texts
are written once, for the web app and the channels. Placeholders use the web syntax ``{name}``.
"""

import json
import re
from functools import cache
from importlib import resources
from typing import Any

from ferryway_central.notify.events import EventId, Severity

FALLBACK = "en"
_PLACEHOLDER = re.compile(r"\{(\w+)\}")
MISSING = "\u2013"  # en dash


@cache
def _catalogs() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        resources.files("ferryway_central.notify").joinpath("catalog.json").read_text("utf-8")
    )
    return data


def languages() -> list[str]:
    """Languages with a catalog, English first."""
    return [FALLBACK, *sorted(k for k in _catalogs() if k != FALLBACK)]


def _lookup(language: str, *path: str) -> str:
    for lang in (language, FALLBACK):
        node: Any = _catalogs().get(lang)
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, str):
            return node
    raise KeyError(".".join(path))


def fill(template: str, values: dict[str, str]) -> str:
    """Replace ``{name}``; a missing value becomes a dash."""
    return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), MISSING), template)


def placeholders(template: str) -> set[str]:
    return set(_PLACEHOLDER.findall(template))


def event_title(language: str, event: EventId, values: dict[str, str], *, resolved: bool) -> str:
    template = _lookup(language, "events", event.value, "resolved" if resolved else "title")
    return fill(template, values)


def severity_label(language: str, severity: Severity) -> str:
    return _lookup(language, "severities", severity.value)


def text(language: str, key: str, values: dict[str, str] | None = None) -> str:
    """A text of ``alerts.message``."""
    return fill(_lookup(language, "message", key), values or {})


def reason(language: str, group: str, code: str) -> str:
    """The explanation of a failure code (``group``: ``backup`` or ``catalog``); an unknown
    code is shown as itself."""
    try:
        return _lookup(language, "reasons", group, code)
    except KeyError:
        return text(language, "reasonCode", {"code": code})
