"""A session's own accepts in the engine's filter, on the live engine.

A session naming a way host reaches it through accepts of its container's MAC address in the
provider's accepts' chains, one of each path: they stand through a reload that swaps the tier chains, and go with the
container at its end, at the recovery that meets a container stopped outside the provider, and,
where the netfilter helper cannot run, the end stands with the failure logged.

Docker-gated: collected only with ``TAI_E2E_SANDBOX_DOCKER=1``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

import pytest
from tai42_kit.sandbox import MARKER_WORKSPACE
from tai42_kit.sandbox.conformance_harness import overridden_settings

from tai42_e2e.waiting import wait_for_async

from ._support import (
    ALLOW_HOST,
    WAY_HOST,
    DockerSandbox,
    apply_settings_reach,
    container_of,
    label_filter,
    mac_address_of,
    open_sandbox,
    own_accepts,
    own_accepts_removal_script,
    reaches,
    run_helper,
    session_spec,
)

pytestmark = pytest.mark.needs("no-stack", "helper:docker-engine")

# An image reference no registry serves: the helper cannot run under it.
_ABSENT_IMAGE = "registry.invalid/netfilter:absent"


@pytest.fixture
async def sandbox() -> AsyncIterator[DockerSandbox]:
    async with open_sandbox() as live:
        yield live


def _accepts_of(mac_address: str, rules: list[str]) -> list[str]:
    return [rule for rule in rules if mac_address.lower() in rule.lower()]


async def _listed_as_stopped(sandbox: DockerSandbox, workspace_key: str) -> None:
    """Wait until the engine's container list, which a recovery reads, shows ``workspace_key``'s container stopped.

    The engine answers a kill once the container has stopped, and its list a moment later.
    """
    docker = await sandbox._engine.client()

    async def stopped() -> bool:
        filters = label_filter(f"{MARKER_WORKSPACE}={workspace_key}")
        [container] = await docker.containers.list(all="true", filters=filters)
        return container["State"] == "exited"

    await wait_for_async(
        stopped, deadline=30.0, message=f"the engine never listed the container of {workspace_key} as stopped"
    )


async def test_own_accepts_stand_through_a_reload_and_go_at_the_end(sandbox: DockerSandbox) -> None:
    session = await sandbox.create_session(session_spec("own-reload", network="none", way_hosts=[WAY_HOST.host]))
    mac_address = await mac_address_of(sandbox, session)
    accepts = _accepts_of(mac_address, await own_accepts(sandbox))
    assert len(accepts) == 2
    assert all(f"-d {WAY_HOST.host}/32" in accept for accept in accepts)
    assert await reaches(session, WAY_HOST)

    try:
        with overridden_settings(sandbox, egress_allow=[ALLOW_HOST.host]):
            await apply_settings_reach(sandbox)
            assert _accepts_of(mac_address, await own_accepts(sandbox)) == accepts
            assert await reaches(session, WAY_HOST), "the way host is out of reach after the reload's swap"
    finally:
        await apply_settings_reach(sandbox)

    await session.destroy()
    assert _accepts_of(mac_address, await own_accepts(sandbox)) == []


async def test_the_recovery_removes_the_accepts_of_a_container_stopped_outside(sandbox: DockerSandbox) -> None:
    session = await sandbox.create_session(session_spec("own-stopped", network="none", way_hosts=[WAY_HOST.host]))
    mac_address = await mac_address_of(sandbox, session)
    await (await container_of(sandbox, session)).kill()
    await _listed_as_stopped(sandbox, "own-stopped")

    await sandbox.recover_orphans()

    assert _accepts_of(mac_address, await own_accepts(sandbox)) == []
    assert await sandbox.list_sessions() == []


async def test_an_end_while_the_helper_cannot_run_stands_and_is_logged(
    sandbox: DockerSandbox, caplog: pytest.LogCaptureFixture
) -> None:
    key = "own-no-helper"
    session = await sandbox.create_session(session_spec(key, network="none", way_hosts=[WAY_HOST.host]))
    mac_address = await mac_address_of(sandbox, session)
    settings = sandbox._settings()
    sandbox._settings_override = settings.model_copy(update={"netfilter_image": _ABSENT_IMAGE})
    try:
        with caplog.at_level(logging.ERROR, logger="tai42_sandbox_docker.provider"):
            await session.destroy()
    finally:
        sandbox._settings_override = settings

    docker = await sandbox._engine.client()
    assert await docker.containers.list(all="true", filters=label_filter(f"{MARKER_WORKSPACE}={key}")) == []
    assert any(
        "stand in the engine's filter" in record.getMessage() and mac_address in record.getMessage()
        for record in caplog.records
    ), caplog.text
    await run_helper(
        docker, sandbox._engine, settings.netfilter_image, own_accepts_removal_script(mac_address, [WAY_HOST.host])
    )
    assert _accepts_of(mac_address, await own_accepts(sandbox)) == []
