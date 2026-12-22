"""The engine networks of the sandbox network tiers: one bridge network per tier, named here.

A session's container joins its tier's network and no other.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tai42_contract.sandbox import SandboxNetwork
from tai42_kit.sandbox import PRESENCE_MARKER


@dataclass(frozen=True)
class TierNetwork:
    """One tier's network: its ``name`` on the engine and its ``bridge`` interface, which the filter matches."""

    name: str
    bridge: str


# The driver option naming a bridge network's interface.
_BRIDGE_NAME_OPTION = "com.docker.network.bridge.name"

# The kernel admits an interface name of at most 15 characters.
TIER_NETWORKS: dict[SandboxNetwork, TierNetwork] = {
    "none": TierNetwork(name="tai-sbx-none", bridge="tai-sbx-none0"),
    "internal": TierNetwork(name="tai-sbx-internal", bridge="tai-sbx-int0"),
    "egress": TierNetwork(name="tai-sbx-egress", bridge="tai-sbx-egr0"),
}


def build_network_config(tier: SandboxNetwork) -> dict[str, Any]:
    """The engine NetworkCreate payload of ``tier``'s network.

    No tier's network is the engine's ``Internal`` kind, which has no route out: what a tier
    reaches is the filter's to say, and every tier reaches something beyond its bridge.
    """
    network = TIER_NETWORKS[tier]
    return {
        "Name": network.name,
        "Driver": "bridge",
        "Options": {_BRIDGE_NAME_OPTION: network.bridge},
        "Labels": dict(PRESENCE_MARKER),
    }


def bridge_of(listed: Mapping[str, Any]) -> str | None:
    """The interface name a network, as the engine lists it, fixes for its bridge; ``None`` where it fixes none."""
    return (listed.get("Options") or {}).get(_BRIDGE_NAME_OPTION)
