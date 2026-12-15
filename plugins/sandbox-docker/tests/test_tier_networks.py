"""The engine networks of the tiers."""

from __future__ import annotations

from typing import get_args

import pytest
from tai42_contract.sandbox import SandboxNetwork

from tai42_sandbox_docker.tier_networks import TIER_NETWORKS, build_network_config


def test_every_tier_has_a_network_and_a_bridge_of_its_own() -> None:
    assert set(TIER_NETWORKS) == set(get_args(SandboxNetwork))
    assert len({network.name for network in TIER_NETWORKS.values()}) == len(TIER_NETWORKS)
    assert len({network.bridge for network in TIER_NETWORKS.values()}) == len(TIER_NETWORKS)


@pytest.mark.parametrize(
    ("tier", "name", "bridge"),
    [
        ("none", "tai-sbx-none", "tai-sbx-none0"),
        ("internal", "tai-sbx-internal", "tai-sbx-int0"),
        ("egress", "tai-sbx-egress", "tai-sbx-egr0"),
    ],
)
def test_a_tiers_network_is_a_marked_bridge_whose_interface_is_named(
    tier: SandboxNetwork, name: str, bridge: str
) -> None:
    # The payload is whole: it asks for no ``Internal`` network, on any tier.
    assert build_network_config(tier) == {
        "Name": name,
        "Driver": "bridge",
        "Options": {"com.docker.network.bridge.name": bridge},
        "Labels": {"tai42.sandbox": "1"},
    }


def test_a_bridge_name_is_one_the_kernel_admits() -> None:
    assert all(len(network.bridge) <= 15 for network in TIER_NETWORKS.values())
