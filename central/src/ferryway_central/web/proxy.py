"""Warn about ``X-Forwarded-For`` headers that are ignored.

The client address (audit log, per-client limits) comes from ``X-Forwarded-For`` only when the
peer is listed in ``FERRYWAY_TRUSTED_PROXIES``. A reverse proxy that is not listed (for
example one in another container) makes every client look like the proxy: they then share one
failure limit. :class:`UntrustedForwardedForWarning` logs a warning, once per peer address,
when such a peer sends the header, so the misconfiguration is visible in the log.
"""

import ipaddress
import logging
from typing import Any

log = logging.getLogger(__name__)

MAX_WARNED = 256

type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class TrustedProxies:
    """The entries of ``FERRYWAY_TRUSTED_PROXIES`` (comma-separated addresses, networks or
    ``*``), parsed the way uvicorn's ``ProxyHeadersMiddleware`` reads them."""

    def __init__(self, value: str) -> None:
        entries = [item.strip() for item in value.split(",") if item.strip()]
        self.always = "*" in entries
        self.networks: list[_Network] = []
        self.literals: set[str] = set()
        for entry in entries:
            try:
                self.networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                self.literals.add(entry)

    def __contains__(self, host: object) -> bool:
        if self.always:
            return True
        if not isinstance(host, str) or not host:
            return False
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return host in self.literals
        return any(ip in net for net in self.networks)


class UntrustedForwardedForWarning:
    """ASGI middleware; place it outside ``ProxyHeadersMiddleware`` (it must see the peer)."""

    def __init__(self, app: Any, trusted_proxies: str) -> None:
        self.app = app
        self.trusted = TrustedProxies(trusted_proxies)
        self._warned: set[str] = set()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            self._check(scope)
        await self.app(scope, receive, send)

    def _check(self, scope: Any) -> None:
        client = scope.get("client")
        peer = client[0] if client else None
        if peer in self.trusted or peer in self._warned:
            return
        if not any(name == b"x-forwarded-for" for name, _ in scope.get("headers", ())):
            return
        if len(self._warned) >= MAX_WARNED:
            return
        self._warned.add(peer or "")
        log.warning(
            "request from %s carries X-Forwarded-For, but %s is not in FERRYWAY_TRUSTED_PROXIES: "
            "the header is ignored and the client address is the peer's; if a reverse proxy "
            "runs there, add its address or network to FERRYWAY_TRUSTED_PROXIES",
            peer or "an unknown peer",
            peer or "the peer",
        )
