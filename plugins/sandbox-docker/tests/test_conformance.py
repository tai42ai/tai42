"""The kit conformance suite against a REAL Docker engine.

Runs ONLY when ``SANDBOX_DOCKER_TEST_HOST`` names a live engine (the e2e leg
wires it); otherwise it skips LOUDLY with the reason. The unit suite stays green with
no docker anywhere, so this leg is additionally gated behind the ``docker`` marker.
"""

from __future__ import annotations

import os

import pytest
from tai42_contract.sandbox import SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance

from tai42_sandbox_docker.provider import DockerSandbox
from tai42_sandbox_docker.settings import DockerSandboxSettings
from tai42_sandbox_docker.testing import session_objects_reader

# The verbs this provider answers with the refusal of a verb it lacks.
_REFUSED_VERBS = frozenset(
    {"sleep_session", "remove_workspace", "list_dir", "directory_transfer", "prepare_environment"}
)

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
    settings = DockerSandboxSettings(host=_TEST_HOST)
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
        ttl_seconds=300,
    )
    config = SandboxConformanceConfig(
        image=_TEST_IMAGE,
        make_peer=make_peer,
        describe_session_objects=session_objects_reader(settings),
        reject_specs=(reject,),
        refused_verbs=_REFUSED_VERBS,
    )
    try:
        await run_sandbox_conformance(sandbox, config)
    finally:
        # The provider exposes no public close; the aiodocker client each instance lazily built
        # and the connector it dials through are the resources to release, and an unclosed
        # aiohttp session or connector fails the run under ``filterwarnings = ["error"]``.
        for instance in (sandbox, *peers):
            client = instance._client
            if client is not None:
                await client.close()
                await client.connector.close()
