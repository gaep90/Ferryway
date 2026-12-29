"""Request and response models shared by routers. Secret columns never appear here."""

from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ferryway_central.db.models import Language, Role, User


class Input(BaseModel):
    """Base of request bodies: unknown fields are refused."""

    model_config = ConfigDict(extra="forbid")


OverviewSection = Literal["fix", "stacks", "rounds", "destinations", "repositories"]
OverviewColumn = Literal["kind", "health", "last", "days", "next", "size"]


class OverviewPrefs(Input):
    """The Overview as one user wants it (owner decision of 23 Dec): the view, the order of the
    sections and what is left out. The section with the stacks is always shown."""

    view: Literal["table", "calendar", "docks"] = "table"
    sections: list[OverviewSection] = ["fix", "stacks", "rounds", "destinations", "repositories"]
    """Every section, in the user's order."""
    hidden: list[OverviewSection] = []
    columns: list[OverviewColumn] = ["kind", "health", "last", "days", "next"]
    density: Literal["comfortable", "compact"] = "comfortable"
    grouping: Literal["node", "problems"] = "node"
    days: Literal[7, 14, 28] = 14
    """Days of the calendar."""

    @model_validator(mode="after")
    def _lists(self) -> Self:
        every = OverviewPrefs.model_fields["sections"].default
        if sorted(self.sections) != sorted(every):
            raise ValueError("sections must hold every section once")
        if "stacks" in self.hidden:
            raise ValueError("the stacks cannot be hidden")
        if len(set(self.hidden)) != len(self.hidden) or len(set(self.columns)) != len(self.columns):
            raise ValueError("an entry appears twice")
        return self

    @classmethod
    def stored(cls, value: dict[str, Any] | None) -> "OverviewPrefs":
        """The saved choice; the initial values when there is none, or when it was written by a
        version with other sections or views."""
        try:
            return cls.model_validate(value or {})
        except ValidationError:
            return cls()


class UserOut(BaseModel):
    id: UUID
    username: str
    role: Role
    language: Language
    disabled: bool
    mfa_enrolled: bool
    oidc_linked: bool = False
    """An external account of the current provider is linked."""
    has_password: bool = True
    """False: created by an OIDC sign-in, which is their only way in."""
    created_at: datetime

    @classmethod
    def of(
        cls,
        user: User,
        *,
        mfa_enrolled: bool,
        oidc_linked: bool = False,
        has_password: bool = True,
    ) -> "UserOut":
        return cls(
            id=user.id,
            username=user.username,
            role=Role(user.role),
            language=Language(user.language),
            disabled=user.disabled,
            mfa_enrolled=mfa_enrolled,
            oidc_linked=oidc_linked,
            has_password=has_password,
            created_at=user.created_at,
        )


class MeOut(UserOut):
    """The signed-in user: also what only they need to know."""

    overview: OverviewPrefs

    @classmethod
    def of(
        cls,
        user: User,
        *,
        mfa_enrolled: bool,
        oidc_linked: bool = False,
        has_password: bool = True,
    ) -> "MeOut":
        shown = UserOut.of(
            user,
            mfa_enrolled=mfa_enrolled,
            oidc_linked=oidc_linked,
            has_password=has_password,
        )
        return cls(**shown.model_dump(), overview=OverviewPrefs.stored(user.overview_prefs))


Username = Annotated[str, Field(min_length=1, max_length=64)]
Secret = Annotated[str, Field(min_length=1, max_length=1024)]
Code = Annotated[str, Field(min_length=1, max_length=64)]


class Mode(BaseModel):
    mode: Literal["setup", "ready"]
