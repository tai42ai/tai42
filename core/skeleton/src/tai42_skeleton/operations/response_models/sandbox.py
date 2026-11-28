"""Response models for the sandbox operations."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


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


class SandboxPreparedEnvironment(BaseModel):
    """One prepared environment the provider has cached: its definition's digest and the provider's ref."""

    cache_key: str
    ref: str


class SandboxInfo(BaseModel):
    """Sandbox identity plus the always-present resolved ``policy``.

    ``provider``/``module`` are ``null`` and ``sessions`` is 0 when no provider is
    registered (``present`` false). ``network_tiers`` are the tiers the provider declares it
    enforces — empty for a provider that declares none, which offers no network tiers;
    ``egress_allow_list`` is whether the deployment's egress allow-list is set;
    ``prepared_environments`` are the environments the provider has cached.
    """

    present: bool
    provider: str | None = None
    module: str | None = None
    sessions: int
    policy: SandboxPolicy
    network_tiers: list[Literal["none", "internal", "egress"]]
    egress_allow_list: bool
    prepared_environments: list[SandboxPreparedEnvironment]
