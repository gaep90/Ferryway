"""Which way the stack is created on the arrival node (docs/dev/phase2-portainer-design.md, 1.4).

A pure function: the caller says where both nodes stand in Portainer and gives the definition."""

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ferryway_central.definitions import bundle as bundles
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

INSISTS = "insists_on_download"
"""Reason of a route through Portainer: the definition asks for a download at every start, also of
images that are on the node (``pull_policy``), and this move brings the old node's images."""
OLD_NODE, REGISTRY = "old_node", "registry"
"""``choices.images_from``: the old node's own images (the default), or a new download."""

_POLICY = re.compile(
    r"""(?<![\w/.\-])(["']?pull_policy["']?\s*:\s*)"""
    r"""(\$\{[^}\n]*\}|"[^"\n]*"|'[^'\n]*'|[^\s,}#]+)"""
)
_QUIET = frozenset({"missing", "if_not_present", "never"})
"""https://docs.docker.com/reference/compose-file/services/#pull_policy: the values that use an
image that is there. A value that only Compose can work out counts as one that downloads."""


def _downloads(found: "re.Match[str]") -> bool:
    return found[2].strip("\"'") not in _QUIET


def insists(bundle: dict[str, Any] | None) -> bool:
    """Whether starting the definition downloads images that are on the node. Of the further
    files of a Git stack Portainer gives the names only: they may ask for it."""
    bundle = bundle or {}
    texts: list[str] = []
    portainer, compose = bundle.get("portainer"), bundle.get("compose")
    if isinstance(portainer, dict):
        if portainer.get("additional_files"):
            return True
        texts += [portainer["file"]] if isinstance(portainer.get("file"), str) else []
    if isinstance(compose, dict):
        texts += [
            bundles.file_content(f).decode("utf-8", "replace")
            for f in compose.get("files") or []
            if isinstance(f, dict) and not str(f.get("path")).endswith(".env")
        ]
    return any(
        _downloads(found)
        for text in texts
        for line in text.splitlines()
        if not line.lstrip().startswith("#")
        for found in _POLICY.finditer(line)
    )


def without_downloads(text: str) -> str:
    """The same definition, using the images that are on the node."""
    return "".join(
        line
        if line.lstrip().startswith("#")
        else _POLICY.sub(lambda m: f"{m[1]}missing" if _downloads(m) else m[0], line)
        for line in text.splitlines(keepends=True)
    )


def agent_starts(route: str | None, reason: str | None) -> bool:
    """Portainer keeps the stack's record, and the agent creates the containers from the saved
    description: Portainer cannot be told to start a stack without the download."""
    return route == PORTAINER_MOVE and reason == INSISTS


def described(route: str | None, reason: str | None) -> bool:
    """The agent creates the containers from the description: the project's own networks are to
    be there before."""
    return route == AGENT_DESCRIPTION or agent_starts(route, reason)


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
    from_registry: bool = False,
) -> Choice:
    """``arrival``: the Portainer instance the arrival node is matched to, None for a plain
    Docker node. ``old_in_portainer``: the old stack is a Portainer stack.
    ``same_portainer``: both nodes are environments of the Portainer that has it.
    ``checked_version``: the calls of the move were observed on that version. ``name``: the
    stack's own name. ``from_registry``: the images are downloaded again."""
    why_not = INSISTS if not from_registry and insists(bundle) else None
    if arrival is None:
        if old_in_portainer:
            # Portainer's files are in its own volume: on a Docker node there is no Compose file
            # to read, and none is written there (owner decision of 22 Dec).
            return Choice(AGENT_DESCRIPTION, "leaves_portainer")
        return Choice(rplan.agent_route(bundle))
    if old_in_portainer and same_portainer and checked_version and name:
        return Choice(PORTAINER_MOVE, why_not, name)
    possible, why, body = rplan.portainer_route(bundle, stack_kind)
    name = str(body["name"]) if body else None
    del body
    if possible and name:
        return Choice(PORTAINER, why_not, name)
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


__all__ = [
    "AGENT",
    "INSISTS",
    "IN_PORTAINER",
    "OLD_NODE",
    "PORTAINER",
    "PORTAINER_MOVE",
    "REGISTRY",
    "Choice",
    "agent_starts",
    "choose",
    "described",
    "insists",
    "lost",
    "without_downloads",
]
