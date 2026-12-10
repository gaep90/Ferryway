"""Failure limits per client and for the whole central, kept in memory.

A :class:`FailureLimiter` counts recent failures per client (see :func:`client_key`) and in
total. A client that reached ``max_failures`` in the sliding ``window`` is blocked until its
oldest failure leaves the window; when ``global_max`` is set, every client is blocked while the
total reaches it (so many addresses together cannot get past the per-client limit, and the
audit rows written for unauthenticated failures stay bounded).

Clients are keyed by address (:func:`ferryway_central.auth.deps.client_ip`, which honours the
trusted reverse proxies); an IPv6 client by its /64 network, the block one subscriber usually
gets. Memory is bounded: expired entries are pruned and past ``max_clients`` the least recently
failing clients that are not blocked are forgotten. A blocked client is never forgotten: when
every tracked client is blocked, the failures of new clients only count towards the total.
"""

import ipaddress
import logging
import threading
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import datetime, timedelta

from ferryway_central import clock

log = logging.getLogger(__name__)

MAX_CLIENTS = 10_000
IPV6_PREFIX = 64

LOGIN_MAX_FAILURES = 20
LOGIN_GLOBAL_MAX_FAILURES = 300
LOGIN_WINDOW = timedelta(minutes=15)
"""Failed logins and codes allowed per client in the window (unknown users count too), and in
total; then ``/auth/login`` and ``/auth/mfa`` answer 429 before checking any password."""


def client_key(address: str | None) -> str:
    """Counting key of a client address: the IPv4 address, or the /64 network of an IPv6
    address (an IPv4-mapped IPv6 address counts as its IPv4 address)."""
    if not address:
        return "unknown"
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((ip, IPV6_PREFIX), strict=False))
    return str(ip)


class FailureLimiter:
    """At most ``max_failures`` failures per client, and optionally ``global_max`` failures in
    total, in a sliding ``window``. ``name`` labels the warning logged when the total limit is
    reached."""

    def __init__(
        self,
        max_failures: int,
        window: timedelta,
        *,
        global_max: int | None = None,
        max_clients: int = MAX_CLIENTS,
        name: str = "failures",
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.max_failures = max_failures
        self.global_max = global_max
        self.window = window
        self.name = name
        self._max_clients = max_clients
        self._now = now or clock.utcnow
        self._failures: OrderedDict[str, deque[datetime]] = OrderedDict()
        self._all: deque[datetime] = deque(maxlen=global_max) if global_max else deque(maxlen=1)
        self._lock = threading.Lock()

    def _recent(self, key: str, now: datetime) -> deque[datetime] | None:
        failures = self._failures.get(key)
        if failures is None:
            return None
        while failures and failures[0] <= now - self.window:
            failures.popleft()
        if not failures:
            del self._failures[key]
            return None
        return failures

    def _total(self, now: datetime) -> int:
        while self._all and self._all[0] <= now - self.window:
            self._all.popleft()
        return len(self._all)

    def _globally_blocked(self, now: datetime) -> bool:
        return self.global_max is not None and self._total(now) >= self.global_max

    def _client_blocked(self, key: str, now: datetime) -> bool:
        failures = self._recent(key, now)
        return failures is not None and len(failures) >= self.max_failures

    def blocked(self, client: str | None) -> bool:
        """True while ``client`` (an address) or the whole central reached its limit."""
        now = self._now()
        with self._lock:
            return self._globally_blocked(now) or self._client_blocked(client_key(client), now)

    def globally_blocked(self) -> bool:
        """True while the failures of all clients together reached ``global_max``."""
        now = self._now()
        with self._lock:
            return self._globally_blocked(now)

    def add(self, client: str | None) -> None:
        """Count one failure of ``client`` (an address)."""
        now = self._now()
        key = client_key(client)
        with self._lock:
            if self.global_max is not None:
                was_blocked = self._globally_blocked(now)
                self._all.append(now)
                if not was_blocked and self._globally_blocked(now):
                    log.warning(
                        "%d %s from all clients in %d minutes: refusing further attempts for now",
                        self.global_max,
                        self.name,
                        int(self.window.total_seconds() // 60),
                    )
            failures = self._recent(key, now)
            if failures is None:
                failures = self._failures[key] = deque(maxlen=self.max_failures)
            failures.append(now)
            self._failures.move_to_end(key)
            if len(self._failures) > self._max_clients:
                self._shrink(now)

    def _shrink(self, now: datetime) -> None:
        # Forget expired entries, then the oldest clients that are not blocked, down to 90 % of
        # the bound (so the scan does not run on every failure).
        target = self._max_clients * 9 // 10
        for key in list(self._failures):
            failures = self._recent(key, now)
            if len(self._failures) <= target:
                continue
            if failures is not None and len(failures) < self.max_failures:
                del self._failures[key]
        # Only with max_failures == 1 can every entry be blocked: keep the bound anyway.
        while len(self._failures) > self._max_clients:
            self._failures.popitem(last=True)

    def __len__(self) -> int:
        """Number of clients with recent failures (tests, diagnostics)."""
        with self._lock:
            return len(self._failures)
