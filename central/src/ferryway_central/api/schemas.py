"""Request and response models shared by routers. Secret columns never appear here."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from ferryway_central.db.models import Language, Role, User


class Input(BaseModel):
    """Base of request bodies: unknown fields are refused."""

    model_config = ConfigDict(extra="forbid")


class UserOut(BaseModel):
    id: UUID
    username: str
    role: Role
    language: Language
    disabled: bool
    mfa_enrolled: bool
    created_at: datetime

    @classmethod
    def of(cls, user: User, *, mfa_enrolled: bool) -> "UserOut":
        return cls(
            id=user.id,
            username=user.username,
            role=Role(user.role),
            language=Language(user.language),
            disabled=user.disabled,
            mfa_enrolled=mfa_enrolled,
            created_at=user.created_at,
        )


Username = Annotated[str, Field(min_length=1, max_length=64)]
Secret = Annotated[str, Field(min_length=1, max_length=1024)]
Code = Annotated[str, Field(min_length=1, max_length=64)]


class Mode(BaseModel):
    mode: Literal["setup", "ready"]
