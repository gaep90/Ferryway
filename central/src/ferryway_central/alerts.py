"""Alert hooks. Stage 7 turns these into alerts (notification channels, alert list); until
then they only log a warning. Callers make sure each condition is reported once per episode.
"""

import logging
from datetime import datetime

from ferryway_central.db.models import Certificate, Node

log = logging.getLogger(__name__)


def node_unreachable(node: Node, since: datetime) -> None:
    """``node`` has been unreachable (no open channel, or no frame for 90 s) for 10 minutes."""
    # TODO(stage 7): raise the "node unreachable" alert.
    log.warning(
        "node %s (%s) unreachable since %s", node.name, node.id, since.isoformat(timespec="seconds")
    )


def certificate_not_renewed(node: Node, cert: Certificate) -> None:
    """The active certificate of ``node`` expires within 14 days and was not renewed."""
    # TODO(stage 7): raise the "certificate not renewed" alert.
    log.warning(
        "certificate %s of node %s (%s) expires at %s and has not been renewed",
        cert.serial,
        node.name,
        node.id,
        cert.not_after.isoformat(timespec="seconds"),
    )
