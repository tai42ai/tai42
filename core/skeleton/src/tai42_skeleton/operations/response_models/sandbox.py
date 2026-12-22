"""Response models for the sandbox operations."""

from __future__ import annotations

from pydantic import BaseModel
from tai42_contract.sandbox import SandboxNetwork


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
