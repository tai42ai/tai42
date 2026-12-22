"""The door declaration: what one place a request enters the platform declares about itself."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: Where a door's acting principal comes from: the request's ``caller``; the fired ``record``'s
#: bound principal; the ``continuation``'s captured park; the ``platform`` itself (the system door);
#: or no principal at all (``public``: a door served without a bind, which starts nothing).
DoorIdentity = Literal["caller", "record", "continuation", "platform", "public"]

#: What a request on a door may continue: a ``session``; a ``one-shot`` run of its own; nothing.
DoorThread = Literal["session", "one-shot", "none"]

#: A run a request starts directly at a door's entry.
DoorRunKind = Literal["model-call", "tool-run", "tool-submit"]


class DoorDeclaration(BaseModel):
    """One door's declaration, registered under its unique ``name``.

    ``name`` is the one name every record, log line and screen uses for the door. ``identity``
    says where the acting principal comes from, ``thread`` what a request may continue,
    ``may_start`` the runs a request starts at entry, ``studio_page`` the Studio page token
    of the page listing the door's records (``None`` where no page lists them) and ``owner``
    the plugin or core module that registered it. Equality is the fields'. Frozen.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, pattern=r"^\S+$")
    identity: DoorIdentity
    thread: DoorThread
    may_start: tuple[DoorRunKind, ...] = ()
    studio_page: str | None = None
    owner: str = Field(min_length=1)

    @field_validator("may_start")
    @classmethod
    def _unique_run_kinds(cls, value: tuple[DoorRunKind, ...]) -> tuple[DoorRunKind, ...]:
        if len(set(value)) != len(value):
            raise ValueError(f"may_start names a run kind twice: {list(value)!r}")
        return value
