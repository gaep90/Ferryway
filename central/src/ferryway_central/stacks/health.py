"""Health of a stack, from the containers of its last inventory."""

from collections.abc import Iterable, Sequence

from ferryway_central.db.models import Component, ComponentKind


def service_containers(components: Iterable[Component]) -> list[Component]:
    """The present containers of a stack, one-off ones left out."""
    return [
        c
        for c in components
        if c.kind == ComponentKind.CONTAINER.value
        and c.present
        and not ((c.summary or {}).get("compose") or {}).get("oneoff")
    ]


def stack_health(containers: Sequence[Component]) -> str:
    """The worst of the containers with a health check (``unhealthy``, ``starting``,
    ``healthy``), ``none`` (no health check) or ``unknown`` (no container)."""
    if not containers:
        return "unknown"
    states = {(c.summary or {}).get("health", "") for c in containers}
    for state in ("unhealthy", "starting", "healthy"):
        if state in states:
            return state
    return "none"
