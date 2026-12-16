"""The kit sandbox conformance suite against the REAL Docker provider over a live engine.

Each item of the suite is its own test on a sandbox of its own: the session lifecycle, the exec
seam and its deadline, the stop of what a command left in its group, the files verbs and their
bounds, the credential channels, the disks and their markers, the ledger, the claims and each
recovery case, the key's hold, the refusals, the prepared environment, and the network items on
the three tiers, each driven by :class:`tai42_kit.sandbox.SandboxConformanceItem` against
:class:`~tai42_sandbox_docker.provider.DockerSandbox` connected to the rootless-dind engine the
harness ``sandbox`` compose profile stands up, its ledger on the job's Redis. The network probes
dial the profile's private listener and public peers from inside each session;
``TAI_SANDBOX_INTERNAL_CIDRS`` names the profile's private network.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import ProviderCapabilities, SandboxEnvironmentCapability, SandboxSessionSpec
from tai42_kit.sandbox import SANDBOX_CONFORMANCE_ITEMS, SandboxConformanceConfig, SandboxConformanceItem
from tai42_kit.sandbox.conformance_disks import check_a_wake_applies_each_facet_of_the_new_spec
from tai42_kit.sandbox.conformance_env import (
    check_a_package_on_path,
    check_prepared_environment,
    check_the_environment_is_rebuilt_on_a_wake,
)
from tai42_kit.sandbox.conformance_ledger import (
    check_recovery_leaves_an_environment_prepared_since_it_read_the_rows,
    check_recovery_removes_an_environment_no_prepare_holds,
)

from ._support import (
    CONFORMANCE_ENVIRONMENT_TEMPLATE,
    NETWORK_PROBE,
    TEST_IMAGE,
    DockerSandbox,
    engine_settings,
    open_sandbox,
    session_objects_reader,
)

# What this provider's capabilities offer.
_SUPPORTS = ProviderCapabilities(
    tiers=frozenset({"none", "internal", "egress"}),
    egress_allow_list=True,
    internal_cidrs=True,
    isolation=frozenset({"none", "container"}),
    caps=True,
    create_env=True,
    environment=SandboxEnvironmentCapability(form="image", apt=True, custom_image=True),
)

# The bound of one build of the conformance environment template's image on the engine.
_ONE_BUILD_SECONDS = 600

# How many builds of the template's image each item that prepares it may make; every other item
# keeps the suite's own bound.
_BUILDS: dict[str, int] = {
    check_a_wake_applies_each_facet_of_the_new_spec.__name__: 1,
    check_prepared_environment.__name__: 4,
    check_a_package_on_path.__name__: 1,
    check_the_environment_is_rebuilt_on_a_wake.__name__: 1,
    check_recovery_leaves_an_environment_prepared_since_it_read_the_rows.__name__: 1,
    check_recovery_removes_an_environment_no_prepare_holds.__name__: 1,
}

_ITEMS = [
    pytest.param(
        item,
        id=item.name,
        marks=[pytest.mark.timeout(_BUILDS[item.name] * _ONE_BUILD_SECONDS)] if item.name in _BUILDS else [],
    )
    for item in SANDBOX_CONFORMANCE_ITEMS
]


@pytest.mark.needs("no-stack", "helper:docker-engine")
@pytest.mark.parametrize("item", _ITEMS)
async def test_docker_sandbox_conformance_item(item: SandboxConformanceItem) -> None:
    # The provider-appropriate reject spec: a `vm` isolation floor is above the container
    # boundary this provider can give, so it must be refused loudly at create — the
    # conformance spec-reject case made real, not stubbed.
    reject_vm = SandboxSessionSpec(
        image=TEST_IMAGE,
        workspace_key="conf-reject-vm",
        durability="ephemeral",
        network="egress",
        isolation="vm",
        home_path="/home/user",
        ttl_seconds=300,
    )
    settings = engine_settings()

    def make_peer() -> DockerSandbox:
        return DockerSandbox(settings=settings)

    async with open_sandbox() as sandbox:
        ledger_url = sandbox.sandbox_settings().redis_url
        assert ledger_url is not None
        config = SandboxConformanceConfig(
            image=TEST_IMAGE,
            make_peer=make_peer,
            describe=session_objects_reader(settings),
            redis_url=ledger_url,
            supports=_SUPPORTS,
            network_probe=NETWORK_PROBE,
            environment_template=CONFORMANCE_ENVIRONMENT_TEMPLATE,
            reject_specs=(reject_vm,),
        )
        assert await item.run(sandbox, config) is None
