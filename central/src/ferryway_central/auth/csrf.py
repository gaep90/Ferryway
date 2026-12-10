"""CSRF defence: every non-GET request under ``/api/`` must carry ``X-Requested-With: ferryway``.

A cross-site form cannot set custom headers, and a cross-site script cannot either without a
CORS preflight, which the central never allows. Combined with ``SameSite=Strict`` cookies.
"""

import json

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

HEADER = "X-Requested-With"
VALUE = "ferryway"
SAFE_METHODS = frozenset({"GET", "HEAD"})

_BODY = json.dumps({"detail": f"missing {HEADER}: {VALUE} header"}).encode()


class CsrfHeaderMiddleware:
    """Refuses unsafe ``/api/`` requests without the header with 403 (pure ASGI)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and str(scope.get("path", "")).startswith("/api/")
            and scope["method"] not in SAFE_METHODS
            and Headers(scope=scope).get(HEADER) != VALUE
        ):
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(_BODY)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": _BODY})
            return
        await self.app(scope, receive, send)
