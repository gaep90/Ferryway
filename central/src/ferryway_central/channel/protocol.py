"""Channel constants and frame encoding (schema: ``proto/ferryway/agent/v1/channel.proto``)."""

import unicodedata
from datetime import timedelta

from google.protobuf.message import DecodeError  # type: ignore[import-untyped]

from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb

SUPPORTED_PROTOCOL_VERSIONS: tuple[int, ...] = (1,)
"""Protocol versions the central speaks: the current one and the previous one (none yet)."""
CURRENT_PROTOCOL_VERSION = max(SUPPORTED_PROTOCOL_VERSIONS)

MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_HELLO_BYTES = 64 * 1024
"""Hello carries a few short strings: a larger first frame closes the connection."""
HELLO_TIMEOUT = timedelta(seconds=10)
HEARTBEAT_INTERVAL = timedelta(seconds=30)
REACHABLE_WINDOW = timedelta(seconds=90)
"""A node is reachable while its channel is open and its last frame is younger than this."""
UNREACHABLE_ALERT_AFTER = timedelta(minutes=10)
MONITOR_INTERVAL = timedelta(seconds=15)
CLOCK_SKEW_LIMIT = timedelta(seconds=60)
RENEWAL_ALERT_BEFORE = timedelta(days=14)
"""An active certificate that expires within this time was not renewed: alert."""

# WebSocket close codes (RFC 6455 section 7.4; 4000-4999 are for applications).
CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL_ERROR = 1002
CLOSE_UNSUPPORTED_DATA = 1003
CLOSE_TOO_BIG = 1009
CLOSE_TRY_AGAIN_LATER = 1013
CLOSE_REFUSED = 4403
"""Unknown or revoked node (after a ``Refused`` frame)."""
CLOSE_HELLO_TIMEOUT = 4408
CLOSE_SUPERSEDED = 4409
CLOSE_PROTOCOL_VERSION = 4426


MAX_OFFERED_VERSIONS = 16
MAX_PROTOCOL_VERSION = 65535
"""Offered protocol versions above this, or beyond the first 16, are ignored (they would not
fit the database column and could make log lines huge)."""


def clean_text(value: str, size: int) -> str:
    """Text reported by an agent, safe to store and log: control and format characters
    (NUL included, which PostgreSQL refuses in text columns) removed, surrounding spaces
    stripped, at most ``size`` characters."""
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    return kept.strip()[:size]


def sane_versions(offered: list[int] | tuple[int, ...]) -> list[int]:
    """The offered versions that can be real ones (see :data:`MAX_PROTOCOL_VERSION`)."""
    return [v for v in list(offered)[:MAX_OFFERED_VERSIONS] if 0 < v <= MAX_PROTOCOL_VERSION]


class ProtocolError(Exception):
    """A frame that cannot be decoded or is not allowed at this point."""


def negotiate(offered: list[int] | tuple[int, ...]) -> int | None:
    """Highest version both sides speak, or None."""
    common = set(offered) & set(SUPPORTED_PROTOCOL_VERSIONS)
    return max(common) if common else None


def version_refusal_detail(offered: list[int] | tuple[int, ...]) -> str:
    agent = ", ".join(str(v) for v in sorted(set(offered)))
    central = ", ".join(str(v) for v in SUPPORTED_PROTOCOL_VERSIONS)
    return f"agent speaks [{agent}], central speaks [{central}]; update the agent"


def encode(frame: pb.Frame) -> bytes:
    data: bytes = frame.SerializeToString()
    return data


def decode(data: bytes) -> pb.Frame:
    """Parse one frame; :class:`ProtocolError` if it is not a valid ``Frame`` with a body."""
    if len(data) > MAX_FRAME_BYTES:
        raise ProtocolError("frame too large")
    frame = pb.Frame()
    try:
        frame.ParseFromString(data)
    except DecodeError:
        raise ProtocolError("frame cannot be decoded") from None
    if frame.WhichOneof("body") is None:
        raise ProtocolError("frame without a body")
    return frame


def refused(reason: pb.RefusedReason, detail: str) -> pb.Frame:
    return pb.Frame(refused=pb.Refused(reason=reason, detail=detail))
