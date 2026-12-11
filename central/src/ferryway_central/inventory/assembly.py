"""Assembly of inventory chunks (``Inventory`` frames) into one inventory.

The agent splits an inventory into ``chunk_count`` frames of at most 3 MiB, all with the same
``inventory_id``; the host fields come in chunk 0. Chunks are kept per node (a node can never
complete another node's inventory); an incomplete set is dropped :data:`TTL` after its first
chunk, and a node has at most :data:`MAX_PENDING_PER_NODE` incomplete sets.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from ferryway_central.inventory.plain import MAX_LIST, InventoryError, check, plain
from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

TTL = timedelta(seconds=60)
MAX_CHUNKS = 64
"""64 frames of 3 MiB: far more than :data:`MAX_LIST` entries per list need."""
MAX_PENDING_PER_NODE = 4
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


@dataclass
class Assembled:
    """A complete inventory, as plain values (see :mod:`.plain`)."""

    node_id: UUID
    inventory_id: str
    operation_id: str
    taken_at: datetime | None
    host: dict[str, Any]
    stacks: list[dict[str, Any]]
    volumes: list[dict[str, Any]]
    networks: list[dict[str, Any]]
    images: list[dict[str, Any]]
    excluded_ferryway_containers: int
    warnings: list[str]


@dataclass
class _Partial:
    first_at: datetime
    chunk_count: int
    operation_id: str
    chunks: dict[int, pb.Inventory] = field(default_factory=dict)


def _taken_at(ms: int) -> datetime | None:
    if ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


class Assembler:
    def __init__(self) -> None:
        self._partial: dict[tuple[UUID, str], _Partial] = {}

    def pending(self) -> int:
        return len(self._partial)

    def expire(self, now: datetime) -> list[tuple[UUID, str, str]]:
        """Drop incomplete sets older than :data:`TTL`; returns (node, inventory id,
        operation id) of each."""
        gone = [key for key, part in self._partial.items() if now - part.first_at >= TTL]
        dropped = []
        for key in gone:
            part = self._partial.pop(key)
            dropped.append((key[0], key[1], part.operation_id))
        return dropped

    def forget_node(self, node_id: UUID) -> None:
        for key in [k for k in self._partial if k[0] == node_id]:
            del self._partial[key]

    def add(self, node_id: UUID, chunk: pb.Inventory, now: datetime) -> Assembled | None:
        """Add one chunk; the assembled inventory when it was the last one. Raises
        :class:`InventoryError` for an invalid chunk (the set is dropped)."""
        if not _ID.match(chunk.inventory_id):
            raise InventoryError("invalid inventory id")
        if chunk.operation_id and not _ID.match(chunk.operation_id):
            raise InventoryError("invalid operation id")
        count = chunk.chunk_count or 1
        key = (node_id, chunk.inventory_id)
        try:
            if count > MAX_CHUNKS or chunk.chunk_index >= count:
                raise InventoryError("invalid chunk numbering")
            check(chunk)
            part = self._partial.get(key)
            if part is None:
                if sum(1 for k in self._partial if k[0] == node_id) >= MAX_PENDING_PER_NODE:
                    oldest = min(
                        (k for k in self._partial if k[0] == node_id),
                        key=lambda k: self._partial[k].first_at,
                    )
                    del self._partial[oldest]
                part = self._partial[key] = _Partial(now, count, chunk.operation_id)
            if part.chunk_count != count or part.operation_id != chunk.operation_id:
                raise InventoryError("chunks of one inventory disagree")
            if chunk.chunk_index in part.chunks:
                raise InventoryError("chunk sent twice")
            part.chunks[chunk.chunk_index] = chunk
        except InventoryError:
            self._partial.pop(key, None)
            raise
        if len(part.chunks) < part.chunk_count:
            return None
        del self._partial[key]
        return _assemble(node_id, part)


def _assemble(node_id: UUID, part: _Partial) -> Assembled:
    chunks = [part.chunks[i] for i in range(part.chunk_count)]
    first = chunks[0]
    lists: dict[str, list[dict[str, Any]]] = {
        "stacks": [],
        "volumes": [],
        "networks": [],
        "images": [],
    }
    warnings: list[str] = []
    for chunk in chunks:
        for name, out in lists.items():
            out.extend(plain(item) for item in getattr(chunk, name))
            if len(out) > MAX_LIST:
                raise InventoryError(f"{name}: more than {MAX_LIST} entries")
        warnings.extend(plain(chunk)["warnings"])
    return Assembled(
        node_id=node_id,
        inventory_id=first.inventory_id,
        operation_id=part.operation_id,
        taken_at=_taken_at(first.taken_at_unix_ms),
        host=plain(first.host) if first.HasField("host") else {},
        stacks=lists["stacks"],
        volumes=lists["volumes"],
        networks=lists["networks"],
        images=lists["images"],
        excluded_ferryway_containers=max(c.excluded_ferryway_containers for c in chunks),
        warnings=warnings[:100],
    )
