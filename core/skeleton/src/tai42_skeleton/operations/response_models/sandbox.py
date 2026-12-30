"""Request and response models for the sandbox operations."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field
from tai42_contract.sandbox import SandboxNetwork
from tai42_contract.sandbox_profiles import ProfileView

from tai42_skeleton.operations.ownership_acts import ShareWith


class SandboxPolicy(BaseModel):
    """The resolved sandbox policy surfaced to external consumers.

    The network ``egress`` ceiling, the ``isolation`` floor, the
    ``scrub_transcript`` flag and the ``durable`` gate. Present regardless of
    whether a provider is registered.
    """

    egress: str
    isolation: str
    scrub_transcript: bool
    durable: bool


class SandboxInfo(BaseModel):
    """Sandbox identity plus the always-present resolved ``policy``.

    ``provider``/``module`` are ``null`` and every count 0 when no provider is registered
    (``present`` false). ``tiers_enforced`` are the network tiers the provider enforces, in the
    order of their openness; ``egress_allow_list`` is whether the public reach in force is an
    allow-list's, ``false`` with no provider; ``prepared_environments`` counts the ready prepared
    environments and ``sessions`` the session rows.
    """

    present: bool
    provider: str | None = None
    module: str | None = None
    sessions: int
    policy: SandboxPolicy
    tiers_enforced: list[SandboxNetwork]
    egress_allow_list: bool
    prepared_environments: int


class SandboxProfileListView(BaseModel):
    """The sandbox profiles in the caller's reach, in name order."""

    items: list[ProfileView]


class SandboxProfileCreate(BaseModel):
    """What an administrator gives to create a sandbox profile."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    description: str = ""
    network: SandboxNetwork | None = None
    cpu: float | None = None
    memory_mb: int | None = None
    disk_class: str | None = None
    idle_seconds: int
    share_with: ShareWith | None = Field(
        default=None,
        alias="with",
        description="The principals the profile is shared with, or '*' for the whole deployment.",
    )


class SandboxProfileEdit(BaseModel):
    """What an administrator changes of a sandbox profile; a field absent is kept.

    ``network``, ``cpu``, ``memory_mb`` and ``disk_class`` given as ``null`` are cleared; any other ``null`` is an
    absent field.
    """

    model_config = ConfigDict(extra="forbid")

    description: str | None = None
    network: SandboxNetwork | None = None
    cpu: float | None = None
    memory_mb: int | None = None
    disk_class: str | None = None
    idle_seconds: int | None = None


class SandboxProfileDeleted(BaseModel):
    """The name of the sandbox profile deleted."""

    name: str
