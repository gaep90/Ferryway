"""Which way the stack is created on the arrival node (docs/dev/phase2-portainer-design.md, 1.4).

A pure function: the caller says where both nodes stand in Portainer and gives the definition."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ferryway_central.portainer.client import PortainerStack
from ferryway_central.restores import plan as rplan

PORTAINER = "portainer"
"""Portainer creates a new stack on the arrival environment, from the definition's text."""
PORTAINER_MOVE = "portainer_move"
"""Portainer moves its own stack to another of its environments (``migration/move.py``)."""
AGENT_COMPOSE = "agent_compose"
AGENT_DESCRIPTION = "agent_description"
AGENT = frozenset({AGENT_COMPOSE, AGENT_DESCRIPTION})
IN_PORTAINER = frozenset({PORTAINER, PORTAINER_MOVE})
"""Routes where Portainer starts the stack: nothing of the saved definition is read on the node."""


@dataclass(frozen=True)
class Choice:
    route: str
    reason: str | None = None
    name: str | None = None
    """The Portainer stack's name, on a route through Portainer."""


def choose(
    bundle: dict[str, Any] | None,
    stack_kind: str,
    *,
    old_in_portainer: bool,
    arrival: UUID | None,
    same_portainer: bool = False,
    checked_version: bool = True,
    name: str | None = None,
) -> Choice:
    """``arrival``: the Portainer instance the arrival node is matched to, None for a plain
    Docker node. ``old_in_portainer``: the old stack is a Portainer stack.
    ``same_portainer``: both nodes are environments of the Portainer that has it.
    ``checked_version``: the calls of the move were observed on that version. ``name``: the
    stack's own name."""
    if arrival is None:
        if old_in_portainer:
            # Portainer's files are in its own volume: on a Docker node there is no Compose file
            # to read, and none is written there (owner decision of 22 Dec).
            return Choice(AGENT_DESCRIPTION, "leaves_portainer")
        return Choice(rplan.agent_route(bundle))
    if old_in_portainer and same_portainer and checked_version and name:
        return Choice(PORTAINER_MOVE, None, name)
    possible, why, body = rplan.portainer_route(bundle, stack_kind)
    name = str(body["name"]) if body else None
    del body
    if possible and name:
        return Choice(PORTAINER, None, name)
    return Choice(rplan.agent_route(bundle), why)


def lost(record: PortainerStack | None) -> list[str]:
    """What the old Portainer stack has and a stack created again does not."""
    if record is None:
        return []
    has = (
        ("git", record.git is not None),
        ("webhook", record.webhook),
        ("updates", record.polling),
        ("access", record.access),
    )
    return [name for name, there in has if there]


__all__ = ["AGENT", "IN_PORTAINER", "PORTAINER", "PORTAINER_MOVE", "Choice", "choose", "lost"]
