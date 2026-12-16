"""The process-based fake provider driven in-process: the kit's conformance suite on it, and its own layout.

The suite certifies the session contract every consumer relies on — the disks, sleep and wake,
the prepared environments, the ledger and its claims, each recovery case, the refusals, the tiers
and the allow-list among it — on the fake's host processes and directories, over a real Redis
ledger. The cases after it read what only the host shows: the directories the disks and computes
are named from, the processes a destroy ends, and the readings and refusals of a host process.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    PreparedEnvironment,
    SandboxDiskLostError,
    SandboxError,
    SandboxRefusedError,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    ComputeHolder,
    LabelledObject,
    SandboxConformanceConfig,
    permissive_policy,
    read_standing_computes,
    run_sandbox_conformance,
    write_compute_record,
)
from tai42_kit.sandbox.conformance_harness import conformance_spec, held_runtime, moved_clock, overridden_settings

from tai42_e2e import wait_for_async
from tai42_e2e_fixtures.sandbox_disks import ROOT_SETTING
from tai42_e2e_fixtures.sandbox_proxy import NO_PROXY_SETTING, PROXY_SETTING
from tai42_e2e_fixtures.sandbox_switches import (
    HELD_TRANSFER_FILE,
    HELD_TRANSFER_SECONDS,
    act_held,
    release_held,
)

from .conftest import fixture_module

if TYPE_CHECKING:
    from tai42_e2e_fixtures.sandbox_provider import FakeSandboxSession

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

_IMAGE = "host"
_HOME = "/home/agent"


def _fake_runtime(session: Any) -> FakeSandboxSession:
    """The fake's runtime session behind ``session``."""
    runtime = held_runtime(session)
    if not isinstance(runtime, fixture_module().FakeSandboxSession):
        raise AssertionError(f"the runtime behind {session.id} is no fake session")
    return cast("FakeSandboxSession", runtime)


def _start_time(pid: int) -> int:
    """The start time of process ``pid``, in clock ticks since boot: the 22nd field of its ``stat``."""
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])


def _config(sandbox: Any) -> SandboxConformanceConfig:
    """The fake's conformance config: the cap it cannot enforce is its reject spec, and the tier items
    on, proving its empty declaration and the allow-list's refusal."""
    base = SandboxConformanceConfig(
        image=_IMAGE, make_peer=sandbox.peer, describe_session_objects=sandbox.describe_session_objects
    )
    cap = conformance_spec(base, workspace_key="conf-cap").model_copy(update={"cpu": 1.0})
    return dataclasses.replace(base, reject_specs=(cap,), check_network_tiers=True)


@pytest.mark.timeout(300)
async def test_the_conformance_suite_is_green_on_the_fake(fake_sandbox: Any) -> None:
    await run_sandbox_conformance(fake_sandbox, _config(fake_sandbox))


# ---- the disks and the computes, as the host names them -------------------


async def test_a_persistent_spec_naming_a_home_path_gets_two_disks_named_from_its_key(fake_sandbox: Any) -> None:
    key = "disks-two"
    session = await fake_sandbox.create_session(
        conformance_spec(_config(fake_sandbox), workspace_key=key, durability="persistent", home_path=_HOME)
    )
    try:
        assert session.workspace_path == os.path.realpath(os.path.join(fake_sandbox.root, f"tai-sbx-{key}"))
        home = os.path.realpath(os.path.join(fake_sandbox.root, f"tai-sbx-{key}.home"))
        assert os.path.isdir(home)
        shown = await session.exec(["sh", "-c", 'printf %s "$HOME"'], timeout_seconds=30)
        assert shown.stdout == home, shown
        with pytest.raises(SandboxError):
            await session.get_file(os.path.join(home, "x"))
    finally:
        await session.destroy()
    assert not os.path.exists(home)


# ---- the proxy every command runs with ---------------------------------------

#: A command's proxy variables and those of a child it starts, as the child prints them.
_PROXY_VARIABLES = (
    'printf "%s|%s|%s" "${HTTPS_PROXY-unset}" "${HTTP_PROXY-unset}" "${NO_PROXY-unset}"; '
    'sh -c \'printf "/%s|%s|%s" "${HTTPS_PROXY-unset}" "${HTTP_PROXY-unset}" "${NO_PROXY-unset}"\''
)


async def test_the_proxy_its_setting_names_reaches_every_command_and_its_child_over_the_session_s_own(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PROXY_SETTING, "http://127.0.0.1:9")
    monkeypatch.setenv(NO_PROXY_SETTING, "127.0.0.1,localhost")
    proxied = fake_sandbox.peer()
    proxied.bind_policy(permissive_policy())
    spec = conformance_spec(_config(proxied), workspace_key="proxied", durability="ephemeral").model_copy(
        update={"env": {"HTTPS_PROXY": SecretStr("http://elsewhere:1")}}
    )
    session = await proxied.create_session(spec)
    try:
        shown = await session.exec(["sh", "-c", _PROXY_VARIABLES], timeout_seconds=30)
    finally:
        await session.destroy()
    expected = "http://127.0.0.1:9|http://127.0.0.1:9|127.0.0.1,localhost"
    assert shown.stdout == f"{expected}/{expected}", shown


async def test_a_command_runs_with_no_proxy_variable_where_the_setting_names_none(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(
        conformance_spec(_config(fake_sandbox), workspace_key="unproxied", durability="ephemeral")
    )
    try:
        shown = await session.exec(["sh", "-c", _PROXY_VARIABLES], timeout_seconds=30)
    finally:
        await session.destroy()
    assert shown.stdout == "unset|unset|unset/unset|unset|unset", shown


async def test_an_exemption_with_no_proxy_to_be_exempt_from_is_refused_at_construction(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(PROXY_SETTING, raising=False)
    monkeypatch.setenv(NO_PROXY_SETTING, "127.0.0.1")
    with pytest.raises(SandboxError, match=PROXY_SETTING):
        fake_sandbox.peer()


async def test_a_persistent_spec_naming_no_home_path_gets_its_one_disk(fake_sandbox: Any) -> None:
    key = "disks-one"
    session = await fake_sandbox.create_session(
        conformance_spec(_config(fake_sandbox), workspace_key=key, durability="persistent")
    )
    try:
        assert session.workspace_path == os.path.realpath(os.path.join(fake_sandbox.root, f"tai-sbx-{key}"))
        assert not os.path.exists(os.path.join(fake_sandbox.root, f"tai-sbx-{key}.home"))
        shown = await session.exec(["sh", "-c", 'printf %s "${HOME-unset}"'], timeout_seconds=30)
        assert shown.stdout == "unset", shown
    finally:
        await session.destroy()


async def test_every_session_s_compute_is_listed_and_the_destroy_of_one_ends_its_processes(fake_sandbox: Any) -> None:
    key = "object-eph"
    kept = await fake_sandbox.create_session(
        conformance_spec(_config(fake_sandbox), workspace_key="object-kept", durability="persistent")
    )
    session = await fake_sandbox.create_session(conformance_spec(_config(fake_sandbox), workspace_key=key))
    try:
        [compute_dir] = fake_sandbox.compute_dirs(key)
        [kept_compute_dir] = fake_sandbox.compute_dirs("object-kept")
        assert os.path.dirname(session.workspace_path) == os.path.realpath(compute_dir)
        assert os.path.isfile(os.path.join(compute_dir, "compute.json"))
        assert sorted(await fake_sandbox._list_labelled_objects(), key=lambda obj: obj.workspace_key) == [
            LabelledObject(workspace_key=key, durability="ephemeral", descriptor=compute_dir),
            LabelledObject(workspace_key="object-kept", durability="persistent", descriptor=kept_compute_dir),
        ]
        standing = await read_standing_computes(
            [Path(compute_dir), Path(kept_compute_dir)], end_holder=fake_sandbox._end_held_compute
        )
        assert [compute.record.session_id for compute in standing] == [session.id, kept.id]
        assert [held_runtime(live).id for live in (session, kept)] == [compute_dir, kept_compute_dir]
        runtime = _fake_runtime(session)
        await session.exec_start(["sleep", "60"], timeout_seconds=120)
        assert runtime.command_lines() == ["sleep 60"]
        [listed] = [obj for obj in await fake_sandbox._list_labelled_objects() if obj.workspace_key == key]
        assert await fake_sandbox._destroy_labelled_object(listed) is True
        assert runtime.command_lines() == []
        assert not os.path.exists(compute_dir)
        assert await fake_sandbox._destroy_labelled_object(listed) is False
    finally:
        await session.destroy()
        await kept.destroy()


async def test_a_compute_whose_holder_is_gone_lists_nothing_and_its_directory_is_removed(fake_sandbox: Any) -> None:
    holder = subprocess.Popen(["true"])
    identity = ComputeHolder(pid=holder.pid, start_time=_start_time(holder.pid))
    holder.wait(timeout=10)
    leftover = os.path.join(fake_sandbox.root, ".compute", "crashed.0123")
    os.makedirs(leftover)
    await write_compute_record(
        Path(leftover), workspace_key="crashed", session_id="sbx-crashed", durability="persistent", holder=identity
    )

    assert await fake_sandbox._list_labelled_objects() == []
    assert not os.path.exists(leftover)


async def test_an_ephemeral_re_create_on_one_key_lands_on_a_fresh_workspace_inside_a_fresh_compute(
    fake_sandbox: Any,
) -> None:
    spec = conformance_spec(_config(fake_sandbox), workspace_key="object-again")
    first = await fake_sandbox.create_session(spec)
    first_path = first.workspace_path
    await first.destroy()
    second = await fake_sandbox.create_session(spec)
    try:
        assert second.workspace_path != first_path
        assert os.path.dirname(second.workspace_path) == os.path.realpath(*fake_sandbox.compute_dirs("object-again"))
        assert os.path.dirname(second.workspace_path) != os.path.dirname(first_path)
    finally:
        await second.destroy()


async def test_a_sleep_ends_the_processes_keeps_the_disks_and_the_wake_runs_the_new_spec(fake_sandbox: Any) -> None:
    key = "sleep-wake"
    config = _config(fake_sandbox)
    first = await fake_sandbox.create_session(
        conformance_spec(
            config, workspace_key=key, durability="persistent", home_path=_HOME, env={"TURN": SecretStr("one")}
        )
    )
    runtime = _fake_runtime(first)
    await first.put_file("kept.txt", b"kept")
    await first.exec(["sh", "-c", 'printf home > "$HOME/kept"'], timeout_seconds=30)
    await first.exec_start(["sleep", "60"], timeout_seconds=120)
    await fake_sandbox.sleep_session(first.id)
    assert runtime.command_lines() == []
    assert os.path.isdir(first.workspace_path)
    woken = await fake_sandbox.create_session(
        conformance_spec(
            config, workspace_key=key, durability="persistent", home_path=_HOME, env={"TURN": SecretStr("two")}
        )
    )
    try:
        assert woken.id == first.id
        assert await woken.get_file("kept.txt") == b"kept"
        shown = await woken.exec(["sh", "-c", 'printf %s "$TURN"; cat "$HOME/kept"'], timeout_seconds=30)
        assert shown.stdout == "twohome", shown
    finally:
        await woken.destroy()


async def _woken_by_a_peer(sandbox: Any, key: str) -> tuple[Any, Any, str]:
    """This worker's held session on ``key``, a peer's woken session of its row, and the woken compute directory."""
    config = _config(sandbox)
    session = await sandbox.create_session(conformance_spec(config, workspace_key=key, durability="persistent"))
    await session.put_file("kept.txt", b"kept")
    peer = sandbox.peer()
    peer.bind_policy(permissive_policy())
    await peer.sleep_session(session.id)
    woken = await peer.create_session(conformance_spec(config, workspace_key=key, durability="persistent"))
    assert woken.id == session.id
    [woken_compute] = sandbox.compute_dirs(key)
    return session, woken, woken_compute


async def test_a_destroy_through_a_handle_a_peer_slept_and_woke_ends_the_woken_compute_with_the_row(
    fake_sandbox: Any,
) -> None:
    key = "stale-destroy"
    session, _, woken_compute = await _woken_by_a_peer(fake_sandbox, key)

    await fake_sandbox.destroy_session(session.id)

    assert await fake_sandbox.session_ledger.read_row(session.id) is None
    assert not os.path.exists(woken_compute)
    assert fake_sandbox.compute_dirs(key) == []
    assert not os.path.exists(fake_sandbox.workspace_disk(key))


async def test_a_sleep_through_a_handle_a_peer_slept_and_woke_stops_the_woken_compute(fake_sandbox: Any) -> None:
    key = "stale-sleep"
    session, _, woken_compute = await _woken_by_a_peer(fake_sandbox, key)

    await fake_sandbox.sleep_session(session.id)

    row = await fake_sandbox.session_ledger.read_row(session.id)
    assert (row.state, row.state_cause) == ("asleep", "sleep")
    assert not os.path.exists(woken_compute)
    assert fake_sandbox.compute_dirs(key) == []
    assert os.path.isfile(os.path.join(fake_sandbox.workspace_disk(key), "kept.txt"))
    await fake_sandbox.destroy_session(session.id)


async def test_remove_workspace_removes_both_disks_of_a_key_no_row_holds(fake_sandbox: Any) -> None:
    key = "remove-both"
    session = await fake_sandbox.create_session(
        conformance_spec(_config(fake_sandbox), workspace_key=key, durability="persistent", home_path=_HOME)
    )
    await session.destroy(remove_workspace=False)
    disks = [os.path.join(fake_sandbox.root, f"tai-sbx-{key}"), os.path.join(fake_sandbox.root, f"tai-sbx-{key}.home")]
    assert all(os.path.isdir(disk) for disk in disks)
    await fake_sandbox.remove_workspace(key)
    assert not any(os.path.exists(disk) for disk in disks)


# ---- the prepared environment ------------------------------------------------


async def test_a_prepare_materialises_its_directory_seeds_the_home_and_the_retention_removes_it(
    fake_sandbox: Any,
) -> None:
    environment = PreparedEnvironment(image=_IMAGE, home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    prepared = os.path.join(fake_sandbox.root, ".prepared", environment.cache_key.replace(":", "-"))
    assert ref.ref == prepared
    assert os.path.isdir(prepared)
    spec = conformance_spec(_config(fake_sandbox), workspace_key="prepared-home", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    session = await fake_sandbox.create_session(spec)
    try:
        shown = await session.exec(["sh", "-c", 'cat "$HOME/.prepared-environment"'], timeout_seconds=30)
        assert shown.stdout == environment.cache_key, shown
    finally:
        await session.destroy()
    retention = fake_sandbox.sandbox_settings().prepared_environment_retention_seconds
    with moved_clock(fake_sandbox, fake_sandbox._now() + timedelta(seconds=retention + 60)):
        assert await fake_sandbox.remove_expired_prepared_environments() == [environment.cache_key]
    assert not os.path.exists(prepared)


async def test_an_image_switch_refuses_or_fails_the_prepare_by_its_name(fake_sandbox: Any) -> None:
    refused = PreparedEnvironment(image="fake-switch/prepare-refused:one", home_path=_HOME)
    with pytest.raises(SandboxRefusedError, match=r"^the fake provider refuses to prepare fake-switch/"):
        await fake_sandbox.prepare_environment(refused)
    failed = PreparedEnvironment(image="fake-switch/prepare-failed:one", home_path=_HOME)
    with pytest.raises(SandboxError, match=r"^the fake provider failed to prepare fake-switch/") as raised:
        await fake_sandbox.prepare_environment(failed)
    assert not isinstance(raised.value, SandboxRefusedError)


async def test_an_image_switch_lets_its_counted_creates_through_then_ends_the_next(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/create-refused-after-1:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(_config(fake_sandbox), workspace_key="switch-create", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    session = await fake_sandbox.create_session(spec)
    await session.destroy()
    with pytest.raises(SandboxRefusedError, match=r"^the fake provider refuses to create fake-switch/"):
        await fake_sandbox.create_session(spec)


async def test_an_image_switch_holds_the_create_after_its_counted_ones_until_the_test_releases_it(
    fake_sandbox: Any,
) -> None:
    environment = PreparedEnvironment(image="fake-switch/create-held-after-1:held-one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(_config(fake_sandbox), workspace_key="switch-held", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    first = await fake_sandbox.create_session(spec)
    await first.destroy(remove_workspace=False)
    assert not act_held(fake_sandbox.root, "held-one")
    second = asyncio.ensure_future(fake_sandbox.create_session(spec))

    async def create_held() -> bool:
        assert not second.done(), "the held create ended before the test released it"
        return act_held(fake_sandbox.root, "held-one")

    await wait_for_async(create_held, deadline=10.0, interval=0.05, message="the provider never marked its held create")
    assert not second.done()
    release_held(fake_sandbox.root, "held-one")
    session = await asyncio.wait_for(second, timeout=10)
    assert not act_held(fake_sandbox.root, "held-one")
    await session.destroy()


async def test_an_image_switch_finds_the_workspace_of_its_counted_creates_lost_at_the_next(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/create-lost-after-1:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(_config(fake_sandbox), workspace_key="switch-lost", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    session = await fake_sandbox.create_session(spec)
    await session.destroy(remove_workspace=False)
    with pytest.raises(SandboxDiskLostError, match=r"^workspace lost: no marker$") as raised:
        await fake_sandbox.create_session(spec)
    assert (raised.value.disk, raised.value.marker_id) == ("workspace", None)
    await fake_sandbox.remove_workspace("switch-lost")


async def test_an_image_switch_fails_the_sleep_of_a_session_over_its_environment(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/sleep-failed:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(_config(fake_sandbox), workspace_key="switch-sleep", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    session = await fake_sandbox.create_session(spec)
    try:
        with pytest.raises(SandboxError, match="the fake provider failed to sleep fake-switch/sleep-failed:one"):
            await fake_sandbox.sleep_session(session.id)
        assert (await session.info()).state == "running"
    finally:
        await session.destroy()


async def test_an_image_switch_fails_its_counted_sleeps_then_lets_the_next_through(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/sleep-failed-for-2:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(
        _config(fake_sandbox), workspace_key="switch-sleep-for", durability="persistent"
    ).model_copy(update={"image": None, "prepared_environment": ref, "home_path": _HOME})
    session = await fake_sandbox.create_session(spec)
    try:
        for _ in range(2):
            with pytest.raises(SandboxError, match="the fake provider failed to sleep fake-switch/sleep-failed-for-2"):
                await fake_sandbox.sleep_session(session.id)
            assert (await session.info()).state == "running"
        await fake_sandbox.sleep_session(session.id)
        assert (await fake_sandbox.session_ledger.read_row(session.id)).state == "asleep"
    finally:
        await fake_sandbox.destroy_session(session.id)


async def test_an_image_switch_holds_a_read_of_its_one_file_open_and_serves_it(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/get-held:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(_config(fake_sandbox), workspace_key="switch-get", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    session = await fake_sandbox.create_session(spec)
    try:
        await session.put_file(HELD_TRANSFER_FILE, b"held")
        await session.put_file("other.txt", b"other")
        loop = asyncio.get_running_loop()
        started = loop.time()
        assert await session.get_file("other.txt") == b"other"
        assert loop.time() - started < HELD_TRANSFER_SECONDS
        assert await session.get_file(HELD_TRANSFER_FILE) == b"held"
        assert loop.time() - started >= HELD_TRANSFER_SECONDS
    finally:
        await session.destroy()


async def _released_read_session(fake_sandbox: Any, tag: str) -> Any:
    environment = PreparedEnvironment(image=f"fake-switch/get-held-to-release:{tag}", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = conformance_spec(_config(fake_sandbox), workspace_key=f"switch-{tag}", durability="persistent").model_copy(
        update={"image": None, "prepared_environment": ref, "home_path": _HOME}
    )
    session = await fake_sandbox.create_session(spec)
    await session.put_file(HELD_TRANSFER_FILE, b"held")
    return session


async def _held_read(fake_sandbox: Any, session: Any, tag: str) -> asyncio.Future[bytes]:
    reading = asyncio.ensure_future(session.get_file(HELD_TRANSFER_FILE))

    async def read_held() -> bool:
        assert not reading.done(), "the held read ended before the test released it"
        return act_held(fake_sandbox.root, tag)

    await wait_for_async(read_held, deadline=10.0, interval=0.05, message="the provider never marked its held read")
    return reading


async def test_an_image_switch_holds_a_read_of_its_one_file_until_the_test_releases_it(fake_sandbox: Any) -> None:
    session = await _released_read_session(fake_sandbox, "released-read")
    try:
        reading = await _held_read(fake_sandbox, session, "released-read")
        assert not reading.done()
        release_held(fake_sandbox.root, "released-read")
        assert await asyncio.wait_for(reading, timeout=10) == b"held"
        assert await session.get_file(HELD_TRANSFER_FILE) == b"held"
    finally:
        await session.destroy()


async def test_a_held_read_whose_compute_ended_meanwhile_fails(fake_sandbox: Any) -> None:
    session = await _released_read_session(fake_sandbox, "ended-read")
    try:
        reading = await _held_read(fake_sandbox, session, "ended-read")
        await fake_sandbox.sleep_session(session.id)
        release_held(fake_sandbox.root, "ended-read")
        with pytest.raises(SandboxError, match="ended under the transfer"):
            await asyncio.wait_for(reading, timeout=10)
    finally:
        await fake_sandbox.destroy_session(session.id)


# ---- what a host process reports and refuses ------------------------------------


async def test_cpu_and_memory_report_null_with_the_reason(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(conformance_spec(_config(fake_sandbox), workspace_key="readings"))
    try:
        info = await session.info()
        assert (info.cpu.value, info.cpu.reason) == (None, "a host process is uncapped")
        assert (info.memory.value, info.memory.reason) == (None, "a host process is uncapped")
    finally:
        await session.destroy()


async def test_the_internal_tier_a_host_process_cannot_confine_is_refused_naming_it(fake_sandbox: Any) -> None:
    assert fake_sandbox.network_tiers == []
    spec = conformance_spec(_config(fake_sandbox), workspace_key="tier-internal").model_copy(
        update={"network": "internal"}
    )
    with pytest.raises(SandboxSpecRejectedError, match="network 'internal'"):
        await fake_sandbox.create_session(spec)


async def test_a_none_spec_is_taken(fake_sandbox: Any) -> None:
    spec = conformance_spec(_config(fake_sandbox), workspace_key="tier-none").model_copy(update={"network": "none"})
    session = await fake_sandbox.create_session(spec)
    try:
        assert (await session.info()).state == "running"
    finally:
        await session.destroy()


async def test_an_egress_spec_is_refused_while_the_allow_list_is_set(fake_sandbox: Any) -> None:
    with (
        overridden_settings(fake_sandbox, egress_allow=["allowed.example.com"]),
        pytest.raises(SandboxSpecRejectedError, match=r"^this provider cannot enforce an egress allow-list$"),
    ):
        await fake_sandbox.create_session(conformance_spec(_config(fake_sandbox), workspace_key="allow-list"))


async def test_a_session_with_no_ttl_is_never_reaped(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(
        conformance_spec(_config(fake_sandbox), workspace_key="no-ttl", ttl_seconds=None)
    )
    try:
        with moved_clock(fake_sandbox, fake_sandbox._now() + timedelta(days=365)):
            assert session.id not in await fake_sandbox.reap()
        assert (await session.info()).state == "running"
    finally:
        await session.destroy()


async def test_the_fake_with_no_root_configured_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ROOT_SETTING, raising=False)
    with pytest.raises(SandboxError, match=r"^SANDBOX_FAKE_ROOT is unset"):
        fixture_module().FakeSandbox()
