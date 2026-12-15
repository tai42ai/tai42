"""The kit conformance suite against a REAL Docker engine.

Runs ONLY when ``SANDBOX_DOCKER_TEST_HOST`` names a live engine (the e2e leg
wires it); otherwise it skips LOUDLY with the reason. The unit suite stays green with
no docker anywhere, so this leg is additionally gated behind the ``docker`` marker.
"""

from __future__ import annotations

import os

import pytest
from tai42_contract.sandbox import ProviderCapabilities, SandboxEnvironmentCapability, SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance

from tai42_sandbox_docker.provider import DockerSandbox
from tai42_sandbox_docker.settings import DockerSandboxSettings
from tai42_sandbox_docker.testing import CONFORMANCE_ENVIRONMENT_TEMPLATE, release_engine, session_objects_reader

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

# The ledger is the in-process Redis every sandbox of a test is given; nothing dials this address.
_LEDGER_URL = "redis://ledger.test:6379/0"

pytestmark = pytest.mark.docker

_TEST_HOST = os.environ.get("SANDBOX_DOCKER_TEST_HOST")
_TEST_IMAGE = os.environ.get("SANDBOX_DOCKER_TEST_IMAGE", "busybox:latest")


@pytest.mark.skipif(
    not _TEST_HOST,
    reason=(
        "SANDBOX_DOCKER_TEST_HOST is not set: the live-engine sandbox conformance leg "
        "needs a real Docker engine and runs at the live-engine e2e stage, not the unit gate."
    ),
)
async def test_docker_sandbox_conformance() -> None:
    assert _TEST_HOST is not None  # guarded by the skipif above
    settings = DockerSandboxSettings(host=_TEST_HOST)  # pyright: ignore[reportCallIssue]  # the netfilter image from env
    sandbox = DockerSandbox(settings=settings)
    peers: list[DockerSandbox] = []

    def make_peer() -> DockerSandbox:
        peers.append(DockerSandbox(settings=settings))
        return peers[-1]

    # The provider-appropriate reject spec: a `vm` isolation floor is above the
    # container boundary this provider can give.
    reject = SandboxSessionSpec(
        image=_TEST_IMAGE,
        workspace_key="conf-reject-vm",
        durability="ephemeral",
        network="egress",
        isolation="vm",
        home_path="/home/user",
        ttl_seconds=300,
    )
    config = SandboxConformanceConfig(
        image=_TEST_IMAGE,
        make_peer=make_peer,
        describe=session_objects_reader(settings),
        redis_url=_LEDGER_URL,
        supports=_SUPPORTS,
        environment_template=CONFORMANCE_ENVIRONMENT_TEMPLATE,
        reject_specs=(reject,),
    )
    try:
        await run_sandbox_conformance(sandbox, config)
    finally:
        # An unclosed aiohttp session or connector fails the run under ``filterwarnings = ["error"]``.
        for instance in (sandbox, *peers):
            await release_engine(instance)
