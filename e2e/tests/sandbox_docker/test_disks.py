"""A persistent session's two volumes, as the live engine holds them.

The workspace and the home are two named volumes of the session's key: a sleep keeps both, and
a wake onto another tier mounts the same two in a container on that tier's network alone.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from ._support import (
    TEST_HOME,
    TIER_NETWORKS,
    DockerSandbox,
    container_of,
    home_volume_name,
    open_sandbox,
    session_spec,
    sh,
    workspace_volume_name,
)

pytestmark = [pytest.mark.needs("no-stack", "helper:docker-engine"), pytest.mark.timeout(600)]


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


async def _volumes_of(docker: Any, key: str) -> dict[str, str]:
    """Each of the key's two volumes by name, with the moment the engine created it."""
    names = (workspace_volume_name(key), home_volume_name(key))
    return {name: (await (await docker.volumes.get(name)).show())["CreatedAt"] for name in names}


async def test_two_volumes_survive_a_sleep_and_a_wake_onto_another_tier(sandbox: DockerSandbox) -> None:
    key = "disks-tier"
    spec = session_spec(key, network="egress", durability="persistent")
    session = await sandbox.create_session(spec)
    await session.put_file("kept.txt", b"workspace")
    await sh(session, f"echo home > {TEST_HOME}/kept.txt")
    docker = await sandbox._engine.client()
    volumes = await _volumes_of(docker, key)

    await sandbox.sleep_session(session.id)
    assert await _volumes_of(docker, key) == volumes

    woken = await sandbox.create_session(spec.model_copy(update={"network": "none"}))
    assert await _volumes_of(docker, key) == volumes
    assert await woken.get_file("kept.txt") == b"workspace"
    assert await sh(woken, f"cat {TEST_HOME}/kept.txt") == "home"
    shown = await (await container_of(sandbox, woken)).show()
    assert set(shown["NetworkSettings"]["Networks"]) == {TIER_NETWORKS["none"].name}
