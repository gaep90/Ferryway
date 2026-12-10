"""Errors of destination and repository requests; the message is safe to show (it never
holds a credential)."""


class DestinationError(Exception):
    def __init__(self, message: str, *, code: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
