"""The sandbox profile as an owned kind: its kind, the law of its name, its record and its view."""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar, Final, Literal

from pydantic import BaseModel, Field, field_validator

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.sandbox.models import SandboxNetwork

#: The sandbox profile kind, a team thing named by its ``name``.
SANDBOX_PROFILE_KIND: Final = OwnedKind(
    level=OwnershipLevel.TEAM,
    key="sandbox-profiles",
    feature="sandbox",
    noun=KindNoun(one="sandbox profile", many="sandbox profiles"),
)

#: The name of the profile a record that names none runs under.
DEFAULT_SANDBOX_PROFILE: Final = "default"

#: The law of a profile's name, which is a path segment of its routes.
SANDBOX_PROFILE_NAME_PATTERN: Final = "^[A-Za-z0-9_-]{1,64}$"


class SandboxProfileFields(BaseModel):
    """What a profile says of a sandbox: its network, its compute, its disk class and its idle time.

    ``network`` ``None`` is the most the reach of the session's person allows; ``cpu`` (cores),
    ``memory_mb`` (MiB) and ``disk_class`` ``None`` are the sandbox provider's own defaults.
    """

    name: str
    description: str = ""
    network: SandboxNetwork | None = None
    cpu: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    memory_mb: int | None = Field(default=None, gt=0)
    disk_class: str | None = Field(default=None, min_length=1)
    idle_seconds: int = Field(gt=0)
    created_at: datetime
    updated_at: datetime

    @field_validator("name")
    @classmethod
    def _require_lawful_name(cls, name: str) -> str:
        if re.fullmatch(SANDBOX_PROFILE_NAME_PATTERN, name) is None:
            raise ValueError(f"sandbox profile name {name} must match {SANDBOX_PROFILE_NAME_PATTERN}")
        return name


class SandboxProfile(SandboxProfileFields, OwnedRecord):
    """One sandbox profile's record; a profile is not renamed and never fires by itself."""

    ownership_kind: ClassVar[OwnedKind] = SANDBOX_PROFILE_KIND


class ProfileView(SandboxProfileFields):
    """A sandbox profile as its doors answer it: its fields and whose it is."""

    owner: str
    visibility: Literal["private", "shared"]
    shared_with: list[str] | Literal["*"] | None
    enabled: bool
    transferred_by: str | None
    transferred_at: datetime | None


__all__ = [
    "DEFAULT_SANDBOX_PROFILE",
    "SANDBOX_PROFILE_KIND",
    "SANDBOX_PROFILE_NAME_PATTERN",
    "ProfileView",
    "SandboxProfile",
    "SandboxProfileFields",
]
