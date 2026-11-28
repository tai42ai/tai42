"""The kit sandbox conformance suite against the REAL Docker provider over a live engine.

Every item of the suite — the session lifecycle, the exec seam and its deadline, the stop of
what a command left in its group, the files verbs and their bounds, the credential channels,
the disks, the ledger, the claims and each recovery case, the key's hold and the refusals —
driven by :func:`tai42_kit.sandbox.run_sandbox_conformance` against
:class:`~tai42_sandbox_docker.provider.DockerSandbox` connected to the rootless-dind engine the
harness ``sandbox`` compose profile stands up, its ledger on the job's Redis. The verbs the
provider lacks are asserted refused in their items' places, and the tier items are off. An
empty return is the certification that the docker provider gives every consumer the same
session contract the process-based fake does on every other e2e leg.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``, and it skips LOUDLY when ``SANDBOX_DOCKER_TEST_HOST``
names no engine.
"""

from __future__ import annotations

import pytest
from tai42_contract.sandbox import SandboxSessionSpec
from tai42_kit.sandbox import SandboxConformanceConfig, run_sandbox_conformance

from ._support import (
    TEST_IMAGE,
    DockerSandbox,
    close_engine_client,
    engine_settings,
    open_sandbox,
    requires_engine,
    session_objects_reader,
)

# The verbs this provider answers with the refusal of a verb it lacks.
_REFUSED_VERBS = frozenset(
    {"sleep_session", "remove_workspace", "list_dir", "directory_transfer", "prepare_environment"}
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
        ttl_seconds=300,
    )
    settings = engine_settings()
    peers: list[DockerSandbox] = []

    def make_peer() -> DockerSandbox:
        peers.append(DockerSandbox(settings=settings))
        return peers[-1]

    config = SandboxConformanceConfig(
        image=TEST_IMAGE,
        make_peer=make_peer,
        describe_session_objects=session_objects_reader(settings),
        reject_specs=(reject_vm,),
        refused_verbs=_REFUSED_VERBS,
    )
    try:
        async with open_sandbox() as sandbox:
            await run_sandbox_conformance(sandbox, config)
    finally:
        for peer in peers:
            await close_engine_client(peer)
