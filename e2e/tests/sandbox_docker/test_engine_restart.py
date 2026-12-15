"""An engine restart under a running provider, on the live engine.

A restart stops every session container and recreates the daemon's network namespace, the
engine's filter with it, empty. The engine's event stream ends with it, which clears the
provider's record of its install: with no call in flight across the restart, the next create
installs the filter again, and so does a prepare's build. The recovery after the restart meets
the sessions that ran across it: their stopped containers removed, the persistent row asleep with
its volumes kept and woken with its workspace's content, the ephemeral row removed.

Docker-gated: the parent conftest keeps this module out of collection unless
``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from tai42_contract.sandbox import PreparedEnvironment, SandboxSessionNotFoundError
from tai42_kit.sandbox import MARKER_WORKSPACE

from ._support import (
    CONFORMANCE_ENVIRONMENT_TEMPLATE,
    PRIVATE_LISTENER,
    PUBLIC_HOST,
    DockerSandbox,
    filter_stands,
    home_volume_name,
    label_filter,
    open_sandbox,
    reaches,
    restart_engine,
    session_spec,
    workspace_volume_name,
)

pytestmark = [pytest.mark.needs("no-stack", "helper:docker-engine"), pytest.mark.timeout(900)]


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


async def test_a_restart_is_met_by_the_recovery_and_the_next_create_installs_the_filter(
    sandbox: DockerSandbox,
) -> None:
    kept_key = "restart-kept"
    kept_spec = session_spec(kept_key, durability="persistent")
    kept = await sandbox.create_session(kept_spec)
    await kept.put_file("kept.txt", b"kept")
    gone = await sandbox.create_session(session_spec("restart-gone"))

    await restart_engine()
    assert not await filter_stands(sandbox), "the engine's filter outlived its restart"

    await sandbox.recover_orphans()
    row = await sandbox.read_session(kept.id)
    assert (row.state, row.state_cause) == ("asleep", "recovered")
    with pytest.raises(SandboxSessionNotFoundError):
        await sandbox.read_session(gone.id)
    docker = await sandbox._engine.client()
    assert await docker.containers.list(all="true", filters=label_filter(MARKER_WORKSPACE)) == []
    volumes = {volume["Name"] for volume in (await docker.volumes.list())["Volumes"] or []}
    assert {workspace_volume_name(kept_key), home_volume_name(kept_key)} <= volumes

    woken = await sandbox.create_session(kept_spec)
    assert await filter_stands(sandbox), "the create after the restart did not install the filter"
    assert await woken.get_file("kept.txt") == b"kept"
    assert await reaches(woken, PUBLIC_HOST)
    assert not await reaches(woken, PRIVATE_LISTENER)


async def test_a_prepare_after_a_restart_installs_the_filter(sandbox: DockerSandbox) -> None:
    # A home of its own gives the definition a key no prepare has built.
    definition = CONFORMANCE_ENVIRONMENT_TEMPLATE.definition.model_copy(update={"home_path": "/root/restart"})
    assert isinstance(definition, PreparedEnvironment)

    await restart_engine()
    assert not await filter_stands(sandbox), "the engine's filter outlived its restart"

    ref = await sandbox.prepare_environment(definition)
    try:
        assert await filter_stands(sandbox), "the prepare after the restart did not install the filter"
    finally:
        await sandbox._remove_environment(ref.cache_key)
