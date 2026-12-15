"""What a docker session holds of the engine, and what it shares with another session, on the live engine.

From inside a live ``egress`` session: the engine's control API answers a plaintext request with
no version payload, its mTLS client identity being the only way in; the session holds no engine
credential and no engine socket; and two sessions' workspaces are apart. What each tier reaches is
the conformance suite's network items.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest

from ._support import (
    DockerSandbox,
    SandboxSession,
    default_gateway,
    http_over_tcp,
    open_sandbox,
    session_spec,
    sh,
)

pytestmark = pytest.mark.needs("no-stack", "helper:docker-engine")

_CONTROL_API_PORT = int(os.environ.get("SANDBOX_DOCKER_CONTROL_API_PORT", "2376"))


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


@pytest.fixture
async def egress_session(sandbox: DockerSandbox) -> SandboxSession:
    # The session is torn down by the sandbox fixture's ledger sweep on exit.
    return await sandbox.create_session(session_spec("iso-egress"))


async def test_control_api_requires_mtls(egress_session: SandboxSession) -> None:
    """The control API is reachable from a session at its network's gateway, through the daemon's
    INPUT chain, which the provider's filter does not hold: a plaintext request, lacking the mTLS
    client identity, never gets a Docker version payload back."""
    gateway = await default_gateway(egress_session)
    response = await http_over_tcp(egress_session, gateway, _CONTROL_API_PORT, "/version")
    assert "ApiVersion" not in response, (
        f"a plaintext request to the control API at {gateway}:{_CONTROL_API_PORT} returned a Docker "
        f"version payload — the mTLS backstop is not in force: {response!r}"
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
