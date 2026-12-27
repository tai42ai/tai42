"""A session's container and the engine's filter: the create's one hold of its lock, and its way hosts' accepts."""

from __future__ import annotations

import asyncio
import logging
import os
from ipaddress import ip_network
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxError, SandboxRefusedError
from tai42_kit.sandbox import put_reach_in_force
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy

from tai42_sandbox_docker.container_config import MARKER_MAC
from tai42_sandbox_docker.installed_filter import installed_filter
from tai42_sandbox_docker.netfilter import (
    JUMPS_SCRIPT,
    RESOLVERS_SCRIPT,
    install_script,
    own_accepts_removal_script,
    own_accepts_script,
)
from tai42_sandbox_docker.provider import DockerSandbox

from .conftest import (
    FakeContainer,
    FakeDocker,
    HelperAnswer,
    answer_helper,
    answer_helper_of_a_restarted_engine,
    docker_sandbox,
    session_spec,
)

_ENGINE = "tcp://engine:2376"
_OPEN_REACH = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())
_WAY_HOSTS = ("192.0.2.1", "2001:db8::1")


def _provider(fake_docker: FakeDocker) -> DockerSandbox:
    fake_docker.seed_image("img:1")
    return docker_sandbox(fake_docker)


async def _create_with_way_hosts(fake_docker: FakeDocker, sandbox: DockerSandbox) -> dict[str, Any]:
    """The compute of a fresh session's row, brought up by the primitive with :data:`_WAY_HOSTS`."""
    session = await sandbox.create_session(session_spec(workspace_key="wsW"))
    row = await sandbox.read_session(session.id)
    await sandbox._destroy_compute(row.provider_ref or {})
    return await sandbox._create_compute(row, session_spec(workspace_key="wsW"), _WAY_HOSTS, None, no_claim_to_lose)


def _container(fake_docker: FakeDocker, ref: dict[str, Any]) -> FakeContainer:
    [container] = [c for c in fake_docker.store_containers if c.id == ref["container"]]
    return container


# -- the filter at a create --------------------------------------------------------


async def test_a_create_with_the_filter_not_installed_installs_it_before_its_container(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    create = fake_docker.containers.create
    helpers_at_create: list[int] = []

    async def _recorded(config: dict[str, Any], *, name: str | None = None) -> Any:
        if config["HostConfig"]["NetworkMode"] != "host":
            helpers_at_create.append(len(fake_docker.helpers))
        return await create(config, name=name)

    monkeypatch.setattr(fake_docker.containers, "create", _recorded)
    await sandbox.create_session(session_spec())

    assert fake_docker.helper_scripts == [RESOLVERS_SCRIPT, install_script(["10.0.2.3"], [], _OPEN_REACH)]
    assert helpers_at_create == [2]
    assert (await installed_filter(_ENGINE)).installed_reach == _OPEN_REACH


async def test_a_create_over_the_installed_filter_asks_the_engine_and_writes_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    await sandbox.create_session(session_spec(workspace_key="ws1"))
    await sandbox.create_session(session_spec(workspace_key="ws2"))
    assert fake_docker.helper_scripts[2:] == [JUMPS_SCRIPT]


async def test_a_create_over_a_restarted_engine_installs_the_filter_before_its_container(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    await sandbox.create_session(session_spec(workspace_key="ws1"))
    fake_docker.helper_answer = answer_helper_of_a_restarted_engine()
    scripts_at_start: list[list[str]] = []
    start = FakeContainer.start

    async def _recorded(container: FakeContainer) -> None:
        scripts_at_start.append(fake_docker.helper_scripts[2:])
        await start(container)

    monkeypatch.setattr(FakeContainer, "start", _recorded)
    await sandbox.create_session(session_spec(workspace_key="ws2"))

    assert scripts_at_start == [[JUMPS_SCRIPT, RESOLVERS_SCRIPT, install_script(["10.0.2.3"], [], _OPEN_REACH)]]


async def test_a_create_whose_install_fails_makes_no_container_and_raises_the_helper_s_error(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (2, "", "iptables-restore: line 4 failed")
    with pytest.raises(SandboxError, match="the engine's filter could not be programmed: iptables-restore: line 4"):
        await sandbox.create_session(session_spec())
    assert fake_docker.store_containers == []


async def test_a_create_in_a_forked_process_takes_a_standing_filter_as_it_is(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    monkeypatch.setattr(os, "getpid", lambda: -1)
    await sandbox.create_session(session_spec())
    assert fake_docker.helper_scripts == [JUMPS_SCRIPT]


async def test_a_create_waits_for_an_act_holding_the_filter_s_lock_once_its_images_are_ensured(
    fake_docker: FakeDocker,
) -> None:
    sandbox = docker_sandbox(fake_docker)
    held = await installed_filter(_ENGINE)
    async with held.lock:
        creating = asyncio.create_task(sandbox.create_session(session_spec()))
        for _ in range(20):
            await asyncio.sleep(0)
        assert fake_docker.pulled == ["img:1"]
        assert fake_docker.store_containers == []
    await creating
    assert len(fake_docker.store_containers) == 1


async def test_a_create_reads_the_reach_again_inside_its_hold(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    put_reach_in_force(
        ReachPolicy(
            allow_list=(),
            engine_hosts=(ReachEntry("engine.example", addresses=(ip_network("203.0.113.5/32"),)),),
            unread_kinds=(),
        )
    )
    held = await installed_filter(_ENGINE)
    async with held.lock:
        creating = asyncio.create_task(sandbox.create_session(session_spec(engine_hosts=["engine.example"])))
        for _ in range(20):
            await asyncio.sleep(0)
        put_reach_in_force(_OPEN_REACH)
    with pytest.raises(SandboxRefusedError, match=r"engine\.example is not in the reach in force"):
        await creating
    assert fake_docker.store_containers == []


# -- the accepts of the way hosts --------------------------------------------------


async def test_a_create_writes_its_way_hosts_accepts_by_one_helper_between_its_container_s_create_and_start(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    started_at_accepts: list[bool] = []

    def _recorded(script: str) -> HelperAnswer:
        if "ensure_rule TAI-SBX-OWN" in script:
            started_at_accepts.extend(c.running for c in fake_docker.store_containers if not c.deleted)
        return answer_helper(script)

    fake_docker.helper_answer = _recorded
    ref = await _create_with_way_hosts(fake_docker, sandbox)

    container = _container(fake_docker, ref)
    assert fake_docker.helper_scripts[-1] == own_accepts_script(container.config["Labels"][MARKER_MAC], _WAY_HOSTS)
    assert started_at_accepts == [False]
    assert container.running


async def test_a_create_whose_accepts_fail_removes_its_container_and_its_accepts_and_raises_the_helper_s_error(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)

    def _accepts_fail(script: str) -> HelperAnswer:
        if "ensure_rule TAI-SBX-OWN" in script:
            return (4, "", "iptables: Resource temporarily unavailable.")
        return answer_helper(script)

    fake_docker.helper_answer = _accepts_fail
    with pytest.raises(SandboxError, match="Resource temporarily unavailable"):
        await _create_with_way_hosts(fake_docker, sandbox)

    made = fake_docker.store_containers[-1]
    assert made.deleted
    assert not made.running
    assert fake_docker.helper_scripts[-1] == own_accepts_removal_script(made.config["Labels"][MARKER_MAC], _WAY_HOSTS)


async def test_a_create_cancelled_at_its_start_removes_its_container(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    at_start = asyncio.Event()

    async def _hangs(container: FakeContainer) -> None:
        at_start.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(FakeContainer, "start", _hangs)
    creating = asyncio.create_task(sandbox.create_session(session_spec()))
    await at_start.wait()
    creating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await creating
    [made] = fake_docker.store_containers
    assert made.deleted


async def test_the_end_of_a_container_with_way_hosts_removes_their_accepts_by_one_helper_once_it_is_gone(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    ref = await _create_with_way_hosts(fake_docker, sandbox)
    container = _container(fake_docker, ref)
    deleted_at_removal: list[bool] = []

    def _recorded(script: str) -> HelperAnswer:
        deleted_at_removal.append(container.deleted)
        return answer_helper(script)

    fake_docker.helper_answer = _recorded
    assert await sandbox._destroy_compute(ref) is True

    assert fake_docker.helper_scripts[-1] == own_accepts_removal_script(
        container.config["Labels"][MARKER_MAC], _WAY_HOSTS
    )
    assert deleted_at_removal == [True]


async def test_the_end_removes_the_accepts_only_once_it_holds_the_filter_s_lock(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    ref = await _create_with_way_hosts(fake_docker, sandbox)
    container = _container(fake_docker, ref)
    helpers = len(fake_docker.helpers)
    held = await installed_filter(_ENGINE)
    async with held.lock:
        ending = asyncio.create_task(sandbox._destroy_compute(ref))
        for _ in range(20):
            await asyncio.sleep(0)
        assert container.deleted
        assert len(fake_docker.helpers) == helpers
    assert await ending is True
    assert fake_docker.helper_scripts[-1] == own_accepts_removal_script(
        container.config["Labels"][MARKER_MAC], _WAY_HOSTS
    )


async def test_accepts_whose_removal_fails_are_logged_and_the_end_stands(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    sandbox = _provider(fake_docker)
    ref = await _create_with_way_hosts(fake_docker, sandbox)
    container = _container(fake_docker, ref)
    fake_docker.helper_answer = lambda script: (4, "", "iptables: Resource temporarily unavailable.")

    with caplog.at_level(logging.ERROR, logger="tai42_sandbox_docker.provider"):
        assert await sandbox._destroy_compute(ref) is True

    assert container.deleted
    [record] = caplog.records
    mac_address = container.config["Labels"][MARKER_MAC]
    assert record.getMessage() == (
        f"the accepts of the removed container {container.id} (MAC address {mac_address}) stand in the engine's "
        "filter: 192.0.2.1, 2001:db8::1"
    )
    assert record.exc_info is not None


async def test_the_end_of_a_container_with_no_way_host_runs_no_helper(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    session = await sandbox.create_session(session_spec())
    helpers = len(fake_docker.helpers)
    await session.destroy()
    assert len(fake_docker.helpers) == helpers
    assert fake_docker.store_containers[0].deleted


async def test_the_end_of_a_container_already_gone_runs_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    assert await sandbox._destroy_compute({"container": "gone"}) is False
    assert fake_docker.helpers == []
