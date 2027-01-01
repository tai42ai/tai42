"""The engine's filter as a loop's generation holds it: the helper run, the install, the event stream and the apply."""

from __future__ import annotations

import asyncio
import logging
from ipaddress import ip_network

import aiohttp  # pyright: ignore[reportMissingImports]
import pytest
from aiodocker.exceptions import DockerError  # pyright: ignore[reportMissingImports]
from tai42_contract.sandbox import SandboxError
from tai42_kit.clients.base import advance_client_epoch
from tai42_kit.loop_bound import close_retired_registries, release_loop_bound_resources
from tai42_kit.sandbox import MARKER_NETWORK, MARKER_ROW, MARKER_SANDBOX, ComputeMarkers, put_reach_in_force
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.sandbox.settings import SandboxSettings

from tai42_sandbox_docker import installed_filter as installed_filter_module
from tai42_sandbox_docker.installed_filter import FilterWriter, InstalledFilter, installed_filter, run_helper
from tai42_sandbox_docker.netfilter import JUMPS_SCRIPT, RESOLVERS_SCRIPT, install_script
from tai42_sandbox_docker.provider import DockerSandbox

from .conftest import (
    JUMPS_LISTING,
    NETFILTER_IMAGE,
    FakeContainer,
    FakeDocker,
    FakeHelperContainer,
    HelperAnswer,
    answer_helper,
    answer_helper_of_a_restarted_engine,
    answer_helper_until_installed,
    docker_sandbox,
)

_ENGINE = "tcp://engine:2376"
_OPEN_REACH = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())
_LISTED_REACH = ReachPolicy(
    allow_list=(ReachEntry("203.0.113.0/24", addresses=(ip_network("203.0.113.0/24"),)),),
    engine_hosts=(),
    unread_kinds=(),
)


def _provider(fake_docker: FakeDocker, **settings_fields: object) -> DockerSandbox:
    return docker_sandbox(fake_docker, **settings_fields)


async def _install(
    fake_docker: FakeDocker, held: InstalledFilter, sandbox: DockerSandbox, reach: ReachPolicy = _OPEN_REACH
) -> None:
    async with held.lock:
        await held.install(FilterWriter(fake_docker, sandbox._engine, NETFILTER_IMAGE, ["10.10.0.0/16"]), reach)


def _running_session(fake_docker: FakeDocker, row_id: str, *, running: bool = True) -> FakeContainer:
    labels = ComputeMarkers(
        workspace_key=f"ws-{row_id}", row_id=row_id, durability="ephemeral", network="egress"
    ).as_text()
    container = FakeContainer(container_id=fake_docker.next_id(), name=None, config={"Labels": labels})
    container.running = running
    fake_docker.store_containers.append(container)
    return container


# -- the helper run ----------------------------------------------------------------


async def test_a_helper_runs_its_script_as_root_with_net_admin_on_the_engine_s_own_network(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (0, "printed\n", "")
    assert await run_helper(fake_docker, sandbox._engine, NETFILTER_IMAGE, "echo printed") == "printed\n"
    [helper] = fake_docker.helpers
    assert helper.config == {
        "Image": NETFILTER_IMAGE,
        "User": "0:0",
        "Entrypoint": ["sh", "-c"],
        "Cmd": ["echo printed"],
        "Labels": {MARKER_SANDBOX: "1"},
        "HostConfig": {"NetworkMode": "host", "CapAdd": ["NET_ADMIN"]},
    }
    assert helper.deleted


async def test_a_helper_that_exits_non_zero_raises_its_stderr_and_is_removed(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (4, "", "iptables: you must be root\n")
    with pytest.raises(
        SandboxError, match=r"^the engine's filter could not be programmed: iptables: you must be root$"
    ):
        await run_helper(fake_docker, sandbox._engine, NETFILTER_IMAGE, "true")
    assert fake_docker.helpers[0].deleted


async def test_a_helper_whose_start_the_engine_refuses_is_removed_and_raises_the_engine_s_error(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)

    def refuse(script: str) -> HelperAnswer:
        raise DockerError(500, "cannot start container")

    fake_docker.helper_answer = refuse
    with pytest.raises(SandboxError, match=r"docker engine error \[500\]: cannot start container"):
        await run_helper(fake_docker, sandbox._engine, NETFILTER_IMAGE, "true")
    assert fake_docker.helpers[0].deleted


async def test_a_helper_run_cancelled_while_it_runs_is_removed(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    started = asyncio.Event()

    async def wait_forever(self: FakeHelperContainer) -> dict[str, int]:
        started.set()
        await asyncio.Event().wait()
        return {"StatusCode": 0}

    monkeypatch.setattr(FakeHelperContainer, "wait", wait_forever)
    task = asyncio.create_task(run_helper(fake_docker, sandbox._engine, NETFILTER_IMAGE, "sleep 60"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake_docker.helpers[0].deleted


# -- the install -------------------------------------------------------------------


async def test_an_install_opens_the_stream_reads_the_resolvers_then_writes_the_rules_made_of_them(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (
        (0, "nameserver 192.168.65.1\n", "") if script == RESOLVERS_SCRIPT else (0, "", "")
    )
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox, _LISTED_REACH)
    assert len(fake_docker.event_streams) == 1
    assert fake_docker.helper_scripts == [
        RESOLVERS_SCRIPT,
        install_script(["192.168.65.1"], ["10.10.0.0/16"], _LISTED_REACH),
    ]
    assert held.installed_reach == _LISTED_REACH
    assert held.stream_open


async def test_an_install_over_an_open_stream_opens_none(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    await _install(fake_docker, held, sandbox)
    assert len(fake_docker.event_streams) == 1
    assert len(fake_docker.helpers) == 4


async def test_an_engine_that_restarts_during_the_install_is_written_once_more_over_a_new_stream(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    restarted: list[str] = []

    def restart_once(script: str) -> HelperAnswer:
        if script != RESOLVERS_SCRIPT and not restarted:
            restarted.append(script)
            fake_docker.end_event_streams()
        return answer_helper(script)

    fake_docker.helper_answer = restart_once
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    assert len(fake_docker.event_streams) == 2
    assert len(fake_docker.helpers) == 4
    assert held.installed_reach == _OPEN_REACH


async def test_the_event_stream_s_response_is_released_at_the_engine_s_end_and_at_the_filter_s_close(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    fake_docker.end_event_streams()
    for _ in range(10):
        await asyncio.sleep(0)
    assert not held.stream_open
    await _install(fake_docker, held, sandbox)
    await held.close()
    assert [stream.released for stream in fake_docker.event_streams] == [True, True]


async def test_an_engine_that_restarts_during_both_installs_fails_the_install(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)

    def restart(script: str) -> HelperAnswer:
        if script != RESOLVERS_SCRIPT:
            fake_docker.end_event_streams()
        return answer_helper(script)

    fake_docker.helper_answer = restart
    held = await installed_filter(_ENGINE)
    with pytest.raises(
        SandboxError,
        match=r"^the engine's filter could not be programmed: the engine restarted during the install$",
    ):
        await _install(fake_docker, held, sandbox)
    assert len(fake_docker.helpers) == 4
    assert held.installed_reach is None


async def test_a_stream_that_cannot_be_opened_fails_the_install_before_any_helper_runs(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.events_error = DockerError(900, "Cannot connect to Docker Engine")
    held = await installed_filter(_ENGINE)
    with pytest.raises(SandboxError, match=r"docker engine error \[900\]"):
        await _install(fake_docker, held, sandbox)
    assert fake_docker.helpers == []
    assert not held.stream_open
    assert held.installed_reach is None


async def test_a_failed_install_clears_the_reach_an_earlier_one_installed(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    fake_docker.helper_answer = lambda script: (1, "", "iptables-restore: line 4 failed")
    with pytest.raises(SandboxError, match="line 4 failed"):
        await _install(fake_docker, held, sandbox)
    assert held.installed_reach is None
    assert held.stream_open


# -- the event stream --------------------------------------------------------------


async def test_the_stream_s_end_clears_the_installed_reach_logs_one_warning_and_runs_no_helper(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=installed_filter_module.__name__):
        fake_docker.end_event_streams()
        while held.stream_open:
            await asyncio.sleep(0)
    assert held.installed_reach is None
    assert len(fake_docker.helpers) == 2
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert f"the event stream of the Docker engine {_ENGINE} ended" in record.getMessage()


async def test_the_generation_s_close_ends_the_stream_and_logs_nothing(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    with caplog.at_level(logging.DEBUG, logger=installed_filter_module.__name__):
        await held.close()
    assert not held.stream_open
    assert caplog.records == []


async def test_a_new_generation_starts_with_the_filter_not_installed_and_the_old_one_s_stream_ended(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    old = await installed_filter(_ENGINE)
    await _install(fake_docker, old, sandbox)
    retired = advance_client_epoch()
    new = await installed_filter(_ENGINE)
    assert new is not old
    assert new.installed_reach is None
    await close_retired_registries(retired)
    assert not old.stream_open
    await _install(fake_docker, new, sandbox)
    assert new.installed_reach == _OPEN_REACH


async def test_the_loop_s_release_ends_the_filter_s_event_stream(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    assert held.stream_open
    await release_loop_bound_resources()
    assert not held.stream_open


async def test_each_event_loop_holds_a_filter_of_its_own(fake_docker: FakeDocker) -> None:
    here = await installed_filter(_ENGINE)

    async def elsewhere() -> InstalledFilter:
        return await installed_filter(_ENGINE)

    assert await asyncio.to_thread(asyncio.run, elsewhere()) is not here


async def test_a_call_that_finds_the_engine_gone_clears_the_loop_s_installed_reach(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    with pytest.raises(SandboxError, match="cannot reach the Docker engine"):
        async with sandbox._engine.typed_errors():
            raise OSError("connection refused")
    assert held.installed_reach is None


async def test_an_engine_error_of_a_lost_connection_clears_the_loop_s_installed_reach(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    sandbox._engine.engine_error(DockerError(500, "internal"))
    assert held.installed_reach == _OPEN_REACH
    sandbox._engine.engine_error(DockerError(900, "Cannot connect to Docker Engine"))
    assert held.installed_reach is None


# -- the install at a start --------------------------------------------------------


async def _ensure(fake_docker: FakeDocker, held: InstalledFilter, sandbox: DockerSandbox, *, forked: bool) -> None:
    async with held.lock:
        await held.ensure_installed(
            FilterWriter(fake_docker, sandbox._engine, NETFILTER_IMAGE, []), _OPEN_REACH, forked=forked
        )


async def test_a_start_over_an_installed_filter_asks_the_engine_and_writes_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    await _ensure(fake_docker, held, sandbox, forked=False)
    assert fake_docker.helper_scripts[2:] == [JUMPS_SCRIPT]
    assert held.installed_reach == _OPEN_REACH


async def test_a_start_over_a_restarted_engine_whose_event_stream_is_silent_installs_again(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    fake_docker.helper_answer = answer_helper_of_a_restarted_engine()
    await _ensure(fake_docker, held, sandbox, forked=False)
    assert held.stream_open
    install = [RESOLVERS_SCRIPT, install_script(["10.0.2.3"], [], _OPEN_REACH)]
    assert fake_docker.helper_scripts[2:] == [JUMPS_SCRIPT, *install]
    await _ensure(fake_docker, held, sandbox, forked=False)
    assert fake_docker.helper_scripts[5:] == [JUMPS_SCRIPT]


async def test_a_filter_whose_bridge_chain_is_not_listed_is_installed_again(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = answer_helper_until_installed(f"{JUMPS_LISTING}--\n{JUMPS_LISTING}--\n")
    held = await installed_filter(_ENGINE)
    await _ensure(fake_docker, held, sandbox, forked=True)
    assert fake_docker.helper_scripts == [JUMPS_SCRIPT, RESOLVERS_SCRIPT, install_script(["10.0.2.3"], [], _OPEN_REACH)]
    await _ensure(fake_docker, held, sandbox, forked=False)
    assert fake_docker.helper_scripts[3:] == [JUMPS_SCRIPT]


async def test_a_start_with_no_installed_reach_installs(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _ensure(fake_docker, held, sandbox, forked=False)
    assert fake_docker.helper_scripts == [RESOLVERS_SCRIPT, install_script(["10.0.2.3"], [], _OPEN_REACH)]
    assert held.installed_reach == _OPEN_REACH


async def test_a_forked_process_takes_a_standing_filter_as_it_is(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _ensure(fake_docker, held, sandbox, forked=True)
    assert fake_docker.helper_scripts == [JUMPS_SCRIPT]
    assert len(fake_docker.event_streams) == 1
    assert held.installed_reach == _OPEN_REACH


async def test_a_forked_process_installs_a_filter_that_does_not_stand(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = answer_helper_of_a_restarted_engine()
    held = await installed_filter(_ENGINE)
    await _ensure(fake_docker, held, sandbox, forked=True)
    assert fake_docker.helper_scripts == [JUMPS_SCRIPT, RESOLVERS_SCRIPT, install_script(["10.0.2.3"], [], _OPEN_REACH)]
    assert held.installed_reach == _OPEN_REACH


async def test_a_forked_process_that_cannot_read_the_filter_fails_and_writes_nothing(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (4, "", "iptables: Permission denied (you must be root)")
    held = await installed_filter(_ENGINE)
    with pytest.raises(SandboxError, match="you must be root"):
        await _ensure(fake_docker, held, sandbox, forked=True)
    assert fake_docker.helper_scripts == [JUMPS_SCRIPT]
    assert held.installed_reach is None


# -- the apply ---------------------------------------------------------------------


async def test_an_apply_writes_the_reach_with_the_internal_cidrs_and_returns_no_row(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    monkeypatch.setattr(sandbox, "sandbox_settings", lambda: SandboxSettings(internal_cidrs=["10.10.0.0/16"]))
    _running_session(fake_docker, "row-1")
    assert await sandbox._apply_reach_policy(_LISTED_REACH) == []
    assert fake_docker.helper_scripts == [
        RESOLVERS_SCRIPT,
        install_script(["10.0.2.3"], ["10.10.0.0/16"], _LISTED_REACH),
    ]
    assert (await installed_filter(_ENGINE)).installed_reach == _LISTED_REACH


async def test_an_apply_pulls_the_helper_image_the_engine_lacks_before_it_runs(fake_docker: FakeDocker) -> None:
    fake_docker.store_images.pop(NETFILTER_IMAGE)
    sandbox = docker_sandbox(fake_docker)
    assert await sandbox._apply_reach_policy(_OPEN_REACH) == []
    assert fake_docker.pulled == [NETFILTER_IMAGE]


async def test_a_failed_apply_returns_every_running_session_s_row_and_logs_the_error(
    fake_docker: FakeDocker, caplog: pytest.LogCaptureFixture
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    _running_session(fake_docker, "row-1")
    _running_session(fake_docker, "row-2")
    _running_session(fake_docker, "row-3", running=False)
    fake_docker.helper_answer = lambda script: (2, "", "ip6tables-restore: line 9 failed")
    with caplog.at_level(logging.ERROR):
        assert await sandbox._apply_reach_policy(_LISTED_REACH) == ["row-1", "row-2"]
    assert held.installed_reach is None
    [record] = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert f"the filter of the Docker engine {_ENGINE}" in record.getMessage()
    assert record.exc_info is not None
    assert "ip6tables-restore: line 9 failed" in str(record.exc_info[1])


async def test_a_failed_apply_with_no_running_session_raises(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (2, "", "iptables-restore: line 3 failed")
    with pytest.raises(SandboxError, match="line 3 failed"):
        await sandbox._apply_reach_policy(_OPEN_REACH)


async def test_a_failed_apply_whose_sessions_cannot_be_listed_raises_the_install_s_error(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (2, "", "iptables-restore: line 3 failed")

    async def unlisted(**_: object) -> list[FakeContainer]:
        raise DockerError(500, "list failed")

    monkeypatch.setattr(fake_docker.containers, "list", unlisted)
    with pytest.raises(SandboxError, match="line 3 failed") as raised:
        await sandbox._apply_reach_policy(_OPEN_REACH)
    assert "list failed" in str(raised.value.__cause__)


async def test_a_failed_apply_over_a_running_container_whose_markers_do_not_read_raises_naming_it(
    fake_docker: FakeDocker,
) -> None:
    sandbox = _provider(fake_docker)
    fake_docker.helper_answer = lambda script: (2, "", "iptables-restore: line 3 failed")
    unread = FakeContainer(
        container_id=fake_docker.next_id(),
        name=None,
        config={"Labels": {MARKER_SANDBOX: "1", MARKER_NETWORK: "egress", MARKER_ROW: "row-1"}},
    )
    unread.running = True
    fake_docker.store_containers.append(unread)
    with pytest.raises(SandboxError, match="line 3 failed") as raised:
        await sandbox._apply_reach_policy(_OPEN_REACH)
    assert f"the session container {unread.id} does not carry the kit's markers" in str(raised.value.__cause__)


async def test_an_apply_whose_helper_image_cannot_be_had_returns_the_running_sessions(
    fake_docker: FakeDocker,
) -> None:
    fake_docker.store_images.pop(NETFILTER_IMAGE)
    sandbox = docker_sandbox(fake_docker, pull_policy="never")
    _running_session(fake_docker, "row-1")
    assert await sandbox._apply_reach_policy(_OPEN_REACH) == ["row-1"]
    assert fake_docker.helpers == []


def _hold_helper_image_inspect(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold every image inspect until the second event is set; the first is set once one waits."""
    real_inspect = fake_docker.images.inspect
    reached = asyncio.Event()
    release = asyncio.Event()

    async def inspect(name: str) -> object:
        reached.set()
        await release.wait()
        return await real_inspect(name)

    monkeypatch.setattr(fake_docker.images, "inspect", inspect)
    return reached, release


async def _hold_runs_the_install_of(fake_docker: FakeDocker, sandbox: DockerSandbox, reach: ReachPolicy) -> None:
    """Assert the next create's or build's hold installs ``reach``, the reach in force it reads."""
    before = len(fake_docker.helper_scripts)
    async with sandbox._filter_installed(fake_docker) as read:
        assert read == reach
    assert fake_docker.helper_scripts[before:] == [
        RESOLVERS_SCRIPT,
        install_script(["10.0.2.3"], sandbox.sandbox_settings().internal_cidrs, reach),
    ]


async def test_an_apply_whose_helper_image_cannot_be_had_leaves_the_next_hold_installing_the_reach_in_force(
    fake_docker: FakeDocker,
) -> None:
    sandbox = docker_sandbox(fake_docker, pull_policy="never")
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    real_image = fake_docker.store_images.pop(NETFILTER_IMAGE)
    _running_session(fake_docker, "row-1")
    put_reach_in_force(_LISTED_REACH)
    assert await sandbox._apply_reach_policy(_LISTED_REACH) == ["row-1"]
    fake_docker.store_images[NETFILTER_IMAGE] = real_image
    await _hold_runs_the_install_of(fake_docker, sandbox, _LISTED_REACH)


@pytest.mark.parametrize("failure", [TimeoutError(), aiohttp.ClientPayloadError("cut")])
async def test_an_apply_whose_helper_image_inspect_fails_on_the_wire_raises_typed_and_the_next_hold_installs(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    real_inspect = fake_docker.images.inspect

    async def inspect(name: str) -> None:
        raise failure

    monkeypatch.setattr(fake_docker.images, "inspect", inspect)
    put_reach_in_force(_LISTED_REACH)
    with pytest.raises(SandboxError, match="cannot reach the Docker engine") as raised:
        await sandbox._apply_reach_policy(_LISTED_REACH)
    assert raised.value.__cause__ is failure
    monkeypatch.setattr(fake_docker.images, "inspect", real_inspect)
    await _hold_runs_the_install_of(fake_docker, sandbox, _LISTED_REACH)


async def test_an_apply_cancelled_before_its_install_leaves_the_next_hold_installing_the_reach_in_force(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    reached, _ = _hold_helper_image_inspect(fake_docker, monkeypatch)
    put_reach_in_force(_LISTED_REACH)
    apply = asyncio.create_task(sandbox._apply_reach_policy(_LISTED_REACH))
    await reached.wait()
    apply.cancel()
    with pytest.raises(asyncio.CancelledError):
        await apply
    await _hold_runs_the_install_of(fake_docker, sandbox, _LISTED_REACH)


async def test_an_apply_failing_with_no_sandbox_error_before_its_install_leaves_the_next_hold_installing(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    real_inspect = fake_docker.images.inspect

    async def inspect(name: str) -> None:
        raise ValueError("the engine's answer is no JSON")

    monkeypatch.setattr(fake_docker.images, "inspect", inspect)
    put_reach_in_force(_LISTED_REACH)
    with pytest.raises(ValueError, match="no JSON"):
        await sandbox._apply_reach_policy(_LISTED_REACH)
    monkeypatch.setattr(fake_docker.images, "inspect", real_inspect)
    await _hold_runs_the_install_of(fake_docker, sandbox, _LISTED_REACH)


async def test_a_hold_while_an_apply_waits_on_its_helper_image_installs_the_reach_in_force(
    fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    await _install(fake_docker, held, sandbox)
    reached, release = _hold_helper_image_inspect(fake_docker, monkeypatch)
    put_reach_in_force(_LISTED_REACH)
    apply = asyncio.create_task(sandbox._apply_reach_policy(_LISTED_REACH))
    await reached.wait()
    await _hold_runs_the_install_of(fake_docker, sandbox, _LISTED_REACH)
    release.set()
    assert await apply == []


async def test_an_apply_waits_for_an_act_holding_the_lock(fake_docker: FakeDocker) -> None:
    sandbox = _provider(fake_docker)
    held = await installed_filter(_ENGINE)
    async with held.lock:
        apply = asyncio.create_task(sandbox._apply_reach_policy(_OPEN_REACH))
        for _ in range(5):
            await asyncio.sleep(0)
        assert fake_docker.helpers == []
    assert await apply == []
    assert len(fake_docker.helpers) == 2
