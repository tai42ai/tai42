"""The kit sandbox conformance suite against the REAL Docker provider over a live engine.

Every item of the suite — the session lifecycle, the exec seam and its deadline, the stop of
what a command left in its group, the files verbs and their bounds, the credential channels,
the disks, the ledger, the claims and each recovery case, the key's hold and the refusals —
driven by :func:`tai42_kit.sandbox.run_sandbox_conformance` against
:class:`~tai42_sandbox_docker.provider.DockerSandbox` connected to the rootless-dind engine the
harness ``sandbox`` compose profile stands up, its ledger on the job's Redis. The verbs the
provider lacks are asserted refused in their items' places, and the tier items are off. A
return is the certification that the docker provider gives every consumer the same
session contract the process-based fake does on every other e2e leg.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``, and it skips LOUDLY when ``SANDBOX_DOCKER_TEST_HOST``
names no engine.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import ProviderCapabilities, SandboxEnvironmentCapability, SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance

from ._support import (
    CONFORMANCE_ENVIRONMENT_TEMPLATE,
    TEST_IMAGE,
    DockerSandbox,
    engine_settings,
    open_sandbox,
    release_engine,
    requires_engine,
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


@requires_engine
@pytest.mark.needs("no-stack", "helper:docker-engine")
@pytest.mark.timeout(900)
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
                environment_template=CONFORMANCE_ENVIRONMENT_TEMPLATE,
                reject_specs=(reject_vm,),
            )
            await run_sandbox_conformance(sandbox, config)
    finally:
        for peer in peers:
            await release_engine(peer)
