"""The kit sandbox conformance suite against the REAL Docker provider over a live engine.

Every item of the suite — the session lifecycle, the exec seam and its deadline, the stop of
what a command left in its group, the files verbs and their bounds, the credential channels,
the disks and their markers, the ledger, the claims and each recovery case, the key's hold, the
refusals, the prepared environment, and the network items on the three tiers — driven by
:func:`tai42_kit.sandbox.run_sandbox_conformance` against
:class:`~tai42_sandbox_docker.provider.DockerSandbox` connected to the rootless-dind engine the
harness ``sandbox`` compose profile stands up, its ledger on the job's Redis. The network probes
dial the profile's private listener and public peers from inside each session
(``_support.NETWORK_PROBE``); ``TAI_SANDBOX_INTERNAL_CIDRS`` names the profile's private network.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import ProviderCapabilities, SandboxEnvironmentCapability, SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance

from ._support import (
    CONFORMANCE_ENVIRONMENT_TEMPLATE,
    NETWORK_PROBE,
    TEST_IMAGE,
    DockerSandbox,
    engine_settings,
    open_sandbox,
    release_engine,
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


@pytest.mark.needs("no-stack", "helper:docker-engine")
@pytest.mark.timeout(1800)
async def test_docker_sandbox_conformance() -> None:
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
    peers: list[DockerSandbox] = []

    def make_peer() -> DockerSandbox:
        peers.append(DockerSandbox(settings=settings))
        return peers[-1]

    try:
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
            await run_sandbox_conformance(sandbox, config)
    finally:
        for peer in peers:
            await release_engine(peer)
