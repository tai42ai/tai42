"""What a provider declares it can do: the facets a create reads before it asks the provider for them.

Every facet defaults to the answer "not offered", so a provider promises only what it declares.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from tai42_contract.sandbox.models import SandboxIsolation, SandboxNetwork

# What a prepared environment is on its provider: an ``image`` its sessions run, a ``directory``
# of the host they run over, or a ``volume`` copied into each session's own.
SandboxEnvironmentForm = Literal["image", "directory", "volume"]


class SandboxEnvironmentCapability(BaseModel):
    """How a provider prepares an environment: its form, and what a definition may ask of it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    form: SandboxEnvironmentForm
    # Whether it installs a definition's ``apt`` packages.
    apt: bool = False
    # Whether it prepares over a definition's own image.
    custom_image: bool = False


class ProviderCapabilities(BaseModel):
    """The facets a provider offers; one it does not offer is refused at create, never downgraded."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The network tiers it enforces as the contract means them.
    tiers: frozenset[SandboxNetwork] = frozenset()
    # Whether it enforces the deployment's egress allow-list on an ``egress`` session.
    egress_allow_list: bool = False
    # Whether its ``internal`` tier reaches the deployment's own network as ``TAI_SANDBOX_INTERNAL_CIDRS``
    # states it, so an ``internal`` session needs the setting.
    internal_cidrs: bool = False
    # The isolation levels its sessions reach.
    isolation: frozenset[SandboxIsolation] = frozenset()
    # Whether it holds a session to its spec's ``cpu`` and ``memory_mb``.
    caps: bool = False
    # Whether it honours a spec's ``env``.
    create_env: bool = False
    # Whether it honours a spec's ``disk_class``.
    disk_classes: bool = False
    # How it prepares an environment; ``None`` where it prepares none.
    environment: SandboxEnvironmentCapability | None = None
