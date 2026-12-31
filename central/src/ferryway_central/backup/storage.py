"""What the backup needs from destinations and repositories (stage 5), as an interface.

Stage 5 (destinations, rclone processes, repositories) is built in a parallel branch. The
backup code calls only :class:`BackupStorage`; the integrator plugs in an adapter over stage
5's ``ensure_repository``, free-space read and maintenance access (``restic -r
rclone:DEST:<root>/repos/<id>`` with the destination's environment) and sets it as
``Runtime.backup_storage``. Until then :class:`UnavailableStorage` makes every backup fail in
the preparation step, before the stack is touched, with a message that says what to do.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from ferryway_central.restic import Restic


class StorageError(Exception):
    """A preparation check failed; ``code`` is stored as the failure reason and the message is
    shown to the user (safe: no credentials, no paths of the destination)."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RepositoryRef:
    """The stack's one repository (stage 5: one repository per stack, on the stack's
    destination)."""

    id: UUID
    destination_id: UUID


@dataclass(frozen=True)
class Space:
    """Free and total bytes of the destination; None when the backend does not report them."""

    free_bytes: int | None
    total_bytes: int | None


MIN_FREE_BYTES = 1024**3
"""A destination that reports less free space than this fails the preparation."""


class BackupStorage(Protocol):
    async def repository_for(
        self, stack_id: UUID, destination_id: UUID | None = None
    ) -> RepositoryRef:
        """The stack's repository, on ``destination_id`` when a schedule names one;
        :class:`StorageError` (``no_destination``) when the stack
        has no destination yet."""
        ...

    async def ensure_repository(
        self, repository_id: UUID, destination_id: UUID | None = None
    ) -> None:
        """Open the repository, creating it with ``restic init`` when it does not exist;
        :class:`StorageError` (``destination_unreachable``, ``repository_password``...)."""
        ...

    async def space(self, repository_id: UUID) -> Space:
        """Free space of the repository's destination (``rclone about``);
        :class:`StorageError` (``destination_unreachable``) when it does not answer."""
        ...

    def restic(self, repository_id: UUID) -> Restic:
        """restic with full access to the repository (central maintenance access)."""
        ...


class UnavailableStorage:
    """Default until stage 5 is merged: no destination can be used."""

    async def repository_for(
        self, stack_id: UUID, destination_id: UUID | None = None
    ) -> RepositoryRef:
        raise StorageError(
            "no destination is available for this stack; add a destination and choose it in "
            "the stack settings",
            code="no_destination",
        )

    async def ensure_repository(
        self, repository_id: UUID, destination_id: UUID | None = None
    ) -> None:
        raise StorageError("destinations are not available", code="no_destination")

    async def space(self, repository_id: UUID) -> Space:
        raise StorageError("destinations are not available", code="no_destination")

    def restic(self, repository_id: UUID) -> Restic:
        raise StorageError("destinations are not available", code="no_destination")
