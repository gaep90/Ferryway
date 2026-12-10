"""Errors of node management; the message is safe to show (never a token or a key)."""


class NodeError(Exception):
    """Refused node operation: HTTP ``status`` and a stable machine ``code``."""

    def __init__(self, message: str, *, status: int = 409, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
