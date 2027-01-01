"""What a docker session holds of the engine, and what it shares with another session, on the live engine.

A session of no tier reaches the engine's own address on its network, where the control API
listens; the control API answers a plaintext request with no version payload, its mTLS client
identity being the only way in; the session holds no engine credential and no engine socket;
two sessions' workspaces are apart; and a port a session listens on is reached by no other session,
on its tier or another, whatever the ``internal`` tier's private network covers. What each tier
reaches is the conformance suite's network items.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable
from typing import get_args
from urllib.parse import urlsplit

import pytest
from tai42_contract.sandbox import SandboxNetwork
from tai42_kit.sandbox import Endpoint
from tai42_kit.sandbox.conformance_harness import overridden_settings

from ._support import (
    TIER_NETWORKS,
    DockerSandbox,
    SandboxSession,
    apply_settings_reach,
    bridge_drops,
    bridge_subnets,
    default_gateway,
    engine_settings,
    filter_stands,
    listens,
    open_sandbox,
    reaches,
    session_spec,
    sh,
)

pytestmark = pytest.mark.needs("no-stack", "helper:docker-engine")

_CONTROL_API_PORT = int(os.environ.get("SANDBOX_DOCKER_CONTROL_API_PORT", "2376"))

# The bound of the control API's answer to a plaintext request.
_ANSWER_SECONDS = 3

_TIERS: tuple[SandboxNetwork, ...] = get_args(SandboxNetwork)

# The port a session listens on at its own address.
_SESSION_PORT = 8765

# How many installs of the filter are timed.
_TIMED_INSTALLS = 5


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


@pytest.fixture
async def egress_session(sandbox: DockerSandbox) -> SandboxSession:
    # The session is torn down by the sandbox fixture's ledger sweep on exit.
    return await sandbox.create_session(session_spec("iso-egress"))


@pytest.mark.parametrize("tier", ["none", "internal", "egress"])
async def test_no_tier_reaches_the_engine_s_own_address(sandbox: DockerSandbox, tier: SandboxNetwork) -> None:
    """A session's dial to its network's gateway, an address of the engine's own, meets the tier's
    chain from ``INPUT``: the control API listening there is reached on no tier."""
    session = await sandbox.create_session(session_spec(f"iso-gateway-{tier}", network=tier))
    gateway = await default_gateway(session)
    assert not await reaches(session, Endpoint(gateway, _CONTROL_API_PORT)), (
        f"a session on the {tier!r} tier reached the engine's control API at its gateway {gateway}"
    )


async def test_control_api_requires_mtls() -> None:
    """A plaintext request to the control API, lacking the mTLS client identity, never gets a Docker
    version payload back."""
    endpoint = urlsplit(engine_settings().host)
    assert endpoint.hostname is not None, endpoint
    assert endpoint.port is not None, endpoint
    reader, writer = await asyncio.open_connection(endpoint.hostname, endpoint.port)
    try:
        writer.write(b"GET /version HTTP/1.0\r\nHost: sandbox\r\n\r\n")
        await writer.drain()
        response = (await asyncio.wait_for(reader.read(), _ANSWER_SECONDS)).decode(errors="replace")
    finally:
        writer.close()
        await writer.wait_closed()
    assert "ApiVersion" not in response, (
        f"a plaintext request to the control API at {endpoint.netloc} returned a Docker version payload — "
        f"the mTLS backstop is not in force: {response!r}"
    )


async def test_session_has_no_engine_credentials(egress_session: SandboxSession) -> None:
    """The session mounts ONLY its own ``/workspace`` and holds NO engine credential:
    the mTLS client identity is absent, the engine socket is absent, and the workspace
    is the one writable mount — so even reaching the control API's TCP endpoint yields
    nothing to authenticate with."""
    assert await sh(egress_session, "test -e /certs/client/key.pem && echo present || echo absent") == "absent", (
        "the session filesystem carries the engine's mTLS client identity under /certs/client"
    )
    assert await sh(egress_session, "test -S /var/run/docker.sock && echo present || echo absent") == "absent", (
        "the session has the engine socket mounted at /var/run/docker.sock"
    )
    # The workspace is the session's own writable root.
    await egress_session.put_file("iso-probe.txt", b"workspace-writable")
    assert await egress_session.get_file("iso-probe.txt") == b"workspace-writable"


async def test_cross_session_workspace_isolation(sandbox: DockerSandbox) -> None:
    """Two sessions are workspace-isolated: a file written in one session's
    ``/workspace`` is not visible in another's — each ephemeral session owns a
    distinct volume, never a shared mount."""
    first = await sandbox.create_session(session_spec("iso-cross-a"))
    second = await sandbox.create_session(session_spec("iso-cross-b"))

    await first.put_file("secret.txt", b"first-only")
    assert first.workspace_path == second.workspace_path, (
        "both sessions expose the same workspace_path root, so a leak would be a mount, not a name"
    )
    assert await sh(second, f"test -e {second.workspace_path}/secret.txt && echo present || echo absent") == "absent", (
        "a file written in one session's workspace was visible in another's — the sessions share a mount"
    )


@pytest.mark.parametrize("other_tier", _TIERS)
@pytest.mark.parametrize("tier", _TIERS)
async def test_a_session_s_port_is_reached_by_no_other_session(
    sandbox: DockerSandbox, tier: SandboxNetwork, other_tier: SandboxNetwork
) -> None:
    """A port a session listens on at its own address is reached from it and from no session of its tier or of
    another, the ``internal`` tier's private network covering both bridges' subnets."""
    listening = await sandbox.create_session(session_spec("iso-port", network=tier))
    other = await sandbox.create_session(session_spec("iso-port-other", network=other_tier))
    try:
        with overridden_settings(sandbox, internal_cidrs=await bridge_subnets(sandbox, (tier, other_tier))):
            await apply_settings_reach(sandbox)
            port = await listens(listening, _SESSION_PORT)
            assert await reaches(listening, port), f"the session does not reach its own port {port}"
            assert not await reaches(other, port), (
                f"a session on the {other_tier!r} tier reached the port {port} of a session on the {tier!r} tier"
            )
    finally:
        await apply_settings_reach(sandbox)


@pytest.mark.parametrize("tier", _TIERS)
async def test_a_dial_between_two_sessions_of_a_tier_meets_the_bridge_chain_s_drop(
    sandbox: DockerSandbox, tier: SandboxNetwork
) -> None:
    """The bridge chain stands in the engine's network namespace with a drop per tier bridge, and the drop of the
    sessions' own bridge is the one their frames meet."""
    listening = await sandbox.create_session(session_spec("iso-drop", network=tier))
    other = await sandbox.create_session(session_spec("iso-drop-other", network=tier))
    port = await listens(listening, _SESSION_PORT)
    before = await bridge_drops(sandbox)
    assert before.keys() == {network.bridge for network in TIER_NETWORKS.values()}
    assert not await reaches(other, port)
    after = await bridge_drops(sandbox)
    bridge = TIER_NETWORKS[tier].bridge
    assert after[bridge] > before[bridge], f"no frame met the drop of {bridge}: {before} then {after}"


async def test_an_install_puts_the_whole_filter_in_force_and_its_time_is_recorded(
    sandbox: DockerSandbox, record_property: Callable[[str, object], None]
) -> None:
    for install in range(_TIMED_INSTALLS):
        started = time.monotonic()
        await apply_settings_reach(sandbox)
        record_property(f"filter_install_{install}_seconds", round(time.monotonic() - started, 3))
    assert await filter_stands(sandbox)
