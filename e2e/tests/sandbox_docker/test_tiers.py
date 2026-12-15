"""What the tiers reach on the live engine, beyond the conformance suite's network items.

A deployment service's name resolves from an ``egress`` session as from an ``internal`` one,
through the engine's resolver; and a reload to an allow-list of two public addresses reaches a
running ``egress`` session, which then reaches both and no other public address, until a reload
to no list opens it again.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_contract.sandbox import SandboxNetwork
from tai42_kit.sandbox.conformance_harness import overridden_settings

from ._support import (
    ALLOW_HOST,
    DENY_HOST,
    NETWORK_PROBE,
    PRIVATE_LISTENER,
    PRIVATE_LISTENER_NAME,
    PUBLIC_HOST,
    DockerSandbox,
    apply_settings_reach,
    open_sandbox,
    reaches,
    session_spec,
)

pytestmark = pytest.mark.needs("no-stack", "helper:docker-engine")


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


@pytest.mark.parametrize("tier", ["internal", "egress"])
async def test_a_deployment_service_s_name_resolves_through_the_engine(
    sandbox: DockerSandbox, tier: SandboxNetwork
) -> None:
    session = await sandbox.create_session(session_spec(f"tiers-name-{tier}", network=tier))
    answer = await session.exec(
        list(NETWORK_PROBE.resolve(PRIVATE_LISTENER_NAME)), timeout_seconds=NETWORK_PROBE.timeout_seconds + 20
    )
    assert answer.exit_code == 0, answer
    assert PRIVATE_LISTENER.host in answer.stdout.split(), answer


async def test_a_reload_to_two_allowed_addresses_reaches_a_running_session(sandbox: DockerSandbox) -> None:
    session = await sandbox.create_session(session_spec("tiers-allow"))
    assert await reaches(session, DENY_HOST)
    try:
        with overridden_settings(sandbox, egress_allow=[PUBLIC_HOST.host, ALLOW_HOST.host]):
            await apply_settings_reach(sandbox)
            assert await reaches(session, PUBLIC_HOST)
            assert await reaches(session, ALLOW_HOST)
            assert not await reaches(session, DENY_HOST)
    finally:
        await apply_settings_reach(sandbox)
    assert await reaches(session, DENY_HOST)
