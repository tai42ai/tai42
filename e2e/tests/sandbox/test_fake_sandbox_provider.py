"""The process-based fake provider driven in-process: the kit's conformance suite on it, and its own layout.

The suite certifies the session contract every consumer relies on — the disks, sleep and wake,
the prepared environments, the ledger and its claims, each recovery case and the refusals among
it — on the fake's host processes and directories, over a real Redis ledger. The cases after it
read what only the host shows: the directories the disks and computes are named from, the
processes a destroy ends, and the readings and refusals of a host process.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import signal
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    ProviderCapabilities,
    SandboxDurability,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxRefusedError,
    SandboxSpecRejectedError,
)
from tai42_kit.sandbox import (
    Endpoint,
    ListedCompute,
    ListedEnvironment,
    NetworkProbe,
    ReadyEnvironment,
    SandboxConformanceConfig,
    SessionFacts,
    apply_reach,
    permissive_policy,
    run_sandbox_conformance,
)
from tai42_kit.sandbox.conformance_harness import (
    EnvironmentTemplate,
    conformance_spec,
    moved_clock,
    overridden_settings,
    runtime_of,
    tar_of,
)
from tai42_kit.sandbox.environment import path_entries
from tai42_kit.sandbox.host_files import stat_host_path
from tai42_kit.sandbox.tar_members import check_tar_members
from tai42_kit.sandbox.tar_stream import tar_members

from tai42_e2e import wait_for_async
from tai42_e2e_fixtures.platform_resolving import platform_resolving
from tai42_e2e_fixtures.sandbox_computes import compute_records
from tai42_e2e_fixtures.sandbox_disks import DISK_CLASS_FIELD, ROOT_SETTING
from tai42_e2e_fixtures.sandbox_network import RULES_FIELD, host_resolvers, rules_of_field, verdict
from tai42_e2e_fixtures.sandbox_processes import ComputeProcesses
from tai42_e2e_fixtures.sandbox_proxy import NO_PROXY_SETTING, PROXY_SETTING
from tai42_e2e_fixtures.sandbox_switches import (
    HELD_TRANSFER_FILE,
    HELD_TRANSFER_SECONDS,
    act_held,
    release_held,
)

from .conftest import compute_holder, fake_spec, fixture_module

if TYPE_CHECKING:
    from tai42_e2e_fixtures.sandbox_provider import FakeSandboxSession

pytestmark = [pytest.mark.backendless, pytest.mark.needs("no-stack")]

_IMAGE = "host"
_HOME = "/home/agent"

# An environment naming one package per list the directory form installs, each run by the name of its command.
_PACKAGES = PreparedEnvironmentPackages(pip=["conf-pip-tool"], npm=["conf-npm-tool"])
_ENVIRONMENT_TEMPLATE = EnvironmentTemplate(
    definition=PreparedEnvironment(base_image=_IMAGE, packages=_PACKAGES, home_path=_HOME),
    probes=(("conf-pip-tool",), ("conf-npm-tool",)),
)

# What the fake's capabilities offer: the three tiers as rule lists, the allow-list, the internal tier as the
# setting's, a session's env, an environment as a directory, and a disk class.
_SUPPORTS = ProviderCapabilities(
    tiers=frozenset({"none", "internal", "egress"}),
    egress_allow_list=True,
    internal_cidrs=True,
    isolation=frozenset({"none"}),
    create_env=True,
    environment=SandboxEnvironmentCapability(form="directory", custom_image=True),
    disk_classes=True,
)


async def _fake_runtime(session: Any) -> FakeSandboxSession:
    """The fake's runtime session behind ``session``."""
    runtime = await runtime_of(session)
    if not isinstance(runtime, fixture_module().FakeSandboxSession):
        raise AssertionError(f"the runtime behind {session.id} is no fake session")
    return cast("FakeSandboxSession", runtime)


# The deployment's private network the conformance case states; the probe's private listener lies inside it.
_INTERNAL_CIDRS = ["10.111.0.0/24"]

_PROBE_MODULE = "tai42_e2e_fixtures.sandbox_probe"


def _network_probe(root: str) -> NetworkProbe:
    """The probes a fake session runs over its own rule list, and coordinates the list decides.

    The public coordinates are documentation addresses; ``service_name`` is the one name every host
    resolves, through the host's resolver the session's list reaches.
    """
    resolvers = host_resolvers()
    if not resolvers:
        raise RuntimeError("the host names no resolver: the fake's sessions reach none")
    probe = ["python", "-m", _PROBE_MODULE]
    return NetworkProbe(
        connect=lambda endpoint: [*probe, "connect", root, str(endpoint)],
        query=lambda resolver, protocol: [*probe, "query", root, resolver, protocol],
        resolve=lambda name: [*probe, "resolve", root, name],
        listen=lambda port: [*probe, "listen", root],
        timeout_seconds=5.0,
        loopback=Endpoint("127.0.0.1", 9),
        resolver=resolvers[0],
        private_listener=Endpoint("10.111.0.9", 9000),
        public_host=Endpoint("192.0.2.80", 80),
        public_resolver="192.0.2.53",
        service_name="localhost",
        service_address="127.0.0.1",
        allow_host=Endpoint("198.51.100.10", 443),
        deny_host=Endpoint("198.51.100.20", 443),
        engine_host=Endpoint("203.0.113.10", 443),
        way_host=Endpoint("203.0.113.20", 443),
        resolving=lambda name, address: platform_resolving({name: address}),
    )


def _config(sandbox: Any) -> SandboxConformanceConfig:
    """The fake's conformance config: the cap it cannot enforce is its reject spec, its probes walk each
    session's recorded rule list, and a home path is a directory of the host."""
    base = SandboxConformanceConfig(
        image=_IMAGE,
        make_peer=sandbox.peer,
        describe=sandbox.describe,
        redis_url=sandbox.sandbox_settings().redis_url,
        supports=_SUPPORTS,
        network_probe=_network_probe(sandbox.root),
        check_home_path=False,
        environment_template=_ENVIRONMENT_TEMPLATE,
    )
    cap = conformance_spec(base, workspace_key="conf-cap").model_copy(update={"cpu": 1.0})
    return dataclasses.replace(base, reject_specs=(cap,))


@pytest.mark.timeout(300)
async def test_the_conformance_suite_is_green_on_the_fake(fake_sandbox: Any) -> None:
    with overridden_settings(fake_sandbox, internal_cidrs=_INTERNAL_CIDRS):
        await run_sandbox_conformance(fake_sandbox, _config(fake_sandbox))


# ---- the disks and the computes, as the host names them -------------------


async def test_a_persistent_session_gets_two_disks_named_from_its_key(fake_sandbox: Any) -> None:
    key = "disks-two"
    session = await fake_sandbox.create_session(fake_spec(key, "persistent"))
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


async def test_a_session_s_compute_record_keeps_the_disk_class_its_spec_names(fake_sandbox: Any) -> None:
    classed = await fake_sandbox.create_session(fake_spec("disk-classed", "persistent", disk_class="fast-ssd"))
    plain = await fake_sandbox.create_session(fake_spec("disk-plain", "persistent"))
    try:
        (classed_record,) = compute_records(fake_sandbox.root, "disk-classed")
        (plain_record,) = compute_records(fake_sandbox.root, "disk-plain")
        assert (classed_record.fields[DISK_CLASS_FIELD], plain_record.fields[DISK_CLASS_FIELD]) == ("fast-ssd", None)
    finally:
        await classed.destroy()
        await plain.destroy()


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
    session = await proxied.create_session(fake_spec("proxied", env={"HTTPS_PROXY": SecretStr("http://elsewhere:1")}))
    try:
        shown = await session.exec(["sh", "-c", _PROXY_VARIABLES], timeout_seconds=30)
    finally:
        await session.destroy()
    expected = "http://127.0.0.1:9|http://127.0.0.1:9|127.0.0.1,localhost"
    assert shown.stdout == f"{expected}/{expected}", shown


async def test_a_command_runs_with_no_proxy_variable_where_the_setting_names_none(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(fake_spec("unproxied"))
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


async def test_every_session_s_compute_is_listed_and_the_destroy_of_one_ends_its_processes(fake_sandbox: Any) -> None:
    key = "object-eph"
    kept = await fake_sandbox.create_session(fake_spec("object-kept", "persistent"))
    session = await fake_sandbox.create_session(fake_spec(key))
    try:
        [compute_dir] = fake_sandbox.compute_dirs(key)
        [kept_compute_dir] = fake_sandbox.compute_dirs("object-kept")
        assert os.path.dirname(session.workspace_path) == os.path.realpath(compute_dir)
        assert os.path.isfile(os.path.join(compute_dir, "compute.json"))
        listed = {obj.workspace_key: obj for obj in await fake_sandbox._list_objects()}
        kept_row = await fake_sandbox.read_session(kept.id)
        row = await fake_sandbox.read_session(session.id)
        assert listed == {
            key: ListedCompute(
                workspace_key=key, durability="ephemeral", row_id=session.id, provider_ref=row.provider_ref
            ),
            "object-kept": ListedCompute(
                workspace_key="object-kept", durability="persistent", row_id=kept.id, provider_ref=kept_row.provider_ref
            ),
        }
        assert [row.provider_ref["dir"], kept_row.provider_ref["dir"]] == [compute_dir, kept_compute_dir]
        assert [(await runtime_of(live)).id for live in (session, kept)] == [compute_dir, kept_compute_dir]
        runtime = await _fake_runtime(session)
        await session.exec_start(["sleep", "60"], timeout_seconds=120)
        assert runtime.command_lines() == ["sleep 60"]
        assert await fake_sandbox._destroy_compute(row.provider_ref) is True
        assert runtime.command_lines() == []
        assert not os.path.exists(compute_dir)
        assert await fake_sandbox._destroy_compute(row.provider_ref) is False
    finally:
        await session.destroy()
        await kept.destroy()


async def test_a_compute_whose_holder_is_gone_lists_nothing_and_its_directory_is_removed(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(fake_spec("crashed", "persistent"))
    try:
        ref = (await fake_sandbox.read_session(session.id)).provider_ref
        holder = compute_holder(ref)
        os.kill(holder.pid, signal.SIGKILL)

        async def ended() -> bool:
            return not holder.stands()

        await wait_for_async(ended, deadline=10, message=f"the holder {holder.pid} never ended")
        assert await fake_sandbox._list_objects() == []
        assert not os.path.exists(ref["dir"])
    finally:
        await session.destroy()


async def test_an_ephemeral_re_create_on_one_key_lands_on_a_fresh_workspace_inside_a_fresh_compute(
    fake_sandbox: Any,
) -> None:
    spec = fake_spec("object-again")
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
    first = await fake_sandbox.create_session(fake_spec(key, "persistent", env={"TURN": SecretStr("one")}))
    runtime = await _fake_runtime(first)
    await first.put_file("kept.txt", b"kept")
    await first.exec(["sh", "-c", 'printf home > "$HOME/kept"'], timeout_seconds=30)
    await first.exec_start(["sleep", "60"], timeout_seconds=120)
    await fake_sandbox.sleep_session(first.id)
    assert runtime.command_lines() == []
    assert os.path.isdir(first.workspace_path)
    woken = await fake_sandbox.create_session(fake_spec(key, "persistent", env={"TURN": SecretStr("two")}))
    try:
        assert woken.id == first.id
        assert await woken.get_file("kept.txt") == b"kept"
        shown = await woken.exec(["sh", "-c", 'printf %s "$TURN"; cat "$HOME/kept"'], timeout_seconds=30)
        assert shown.stdout == "twohome", shown
    finally:
        await woken.destroy()


async def _woken_by_a_peer(sandbox: Any, key: str) -> tuple[Any, Any, str]:
    """This worker's held session on ``key``, a peer's woken session of its row, and the woken compute directory."""
    session = await sandbox.create_session(fake_spec(key, "persistent"))
    await session.put_file("kept.txt", b"kept")
    peer = sandbox.peer()
    peer.bind_policy(permissive_policy())
    await peer.sleep_session(session.id)
    woken = await peer.create_session(fake_spec(key, "persistent"))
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
    session = await fake_sandbox.create_session(fake_spec(key, "persistent"))
    await session.destroy(remove_workspace=False)
    disks = [os.path.join(fake_sandbox.root, f"tai-sbx-{key}"), os.path.join(fake_sandbox.root, f"tai-sbx-{key}.home")]
    assert all(os.path.isdir(disk) for disk in disks)
    await fake_sandbox.remove_workspace(key)
    assert not any(os.path.exists(disk) for disk in disks)


# ---- the prepared environment ------------------------------------------------


async def test_a_prepare_of_an_image_materialises_its_directory_with_no_mount_and_the_retention_removes_it(
    fake_sandbox: Any,
) -> None:
    environment = PreparedEnvironment(image=_IMAGE, home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    prepared = os.path.join(fake_sandbox.root, ".prepared", environment.cache_key.replace(":", "-"))
    assert ref.cache_key == environment.cache_key
    assert os.path.isdir(prepared)
    [row] = await fake_sandbox.environment_ledger.list_rows()
    assert row.environment == ReadyEnvironment(mount=None, provider_ref={"directory": prepared})
    assert await fake_sandbox._list_objects() == [ListedEnvironment(cache_key=environment.cache_key)]
    retention = fake_sandbox.sandbox_settings().prepared_environment_retention_seconds
    with moved_clock(fake_sandbox, fake_sandbox._now() + timedelta(seconds=retention + 60)):
        assert await fake_sandbox.remove_expired_prepared_environments() == [environment.cache_key]
    assert not os.path.exists(prepared)


async def test_a_prepare_of_packages_mounts_its_directory_with_one_command_per_package_in_the_kit_s_layout(
    fake_sandbox: Any,
) -> None:
    environment = _ENVIRONMENT_TEMPLATE.definition
    await fake_sandbox.prepare_environment(environment)
    prepared = fake_sandbox.prepared_dir(environment.cache_key)
    [row] = await fake_sandbox.environment_ledger.list_rows()
    assert row.environment == ReadyEnvironment(mount=prepared, provider_ref={"directory": prepared})
    venv_bin, node_bin = path_entries(prepared)
    for command in (os.path.join(venv_bin, "conf-pip-tool"), os.path.join(node_bin, "conf-npm-tool")):
        assert subprocess.run([command], check=False).returncode == 0, command
    assert sorted(os.listdir(venv_bin)) == ["conf-pip-tool"]
    assert sorted(os.listdir(node_bin)) == ["conf-npm-tool"]


@pytest.mark.parametrize(
    ("durability", "listed"), [("persistent", f"{SESSION_MARKER_NAME}\n"), ("ephemeral", "")], ids=["disk", "compute"]
)
async def test_a_new_home_on_a_prepared_environment_holds_only_what_the_manager_writes(
    fake_sandbox: Any, durability: SandboxDurability, listed: str
) -> None:
    ref = await fake_sandbox.prepare_environment(_ENVIRONMENT_TEMPLATE.definition)
    session = await fake_sandbox.create_session(fake_spec(f"home-{durability}", durability, prepared=ref))
    try:
        shown = await session.exec(["sh", "-c", 'ls -A "$HOME"'], timeout_seconds=30)
        assert shown.exit_code == 0, shown
        assert shown.stdout == listed, shown
    finally:
        await session.destroy()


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
    spec = fake_spec("switch-create", "persistent", prepared=ref)
    session = await fake_sandbox.create_session(spec)
    await session.destroy()
    with pytest.raises(SandboxRefusedError, match=r"^the fake provider refuses to create fake-switch/"):
        await fake_sandbox.create_session(spec)


async def test_an_image_switch_holds_the_create_after_its_counted_ones_until_the_test_releases_it(
    fake_sandbox: Any,
) -> None:
    environment = PreparedEnvironment(image="fake-switch/create-held-after-1:held-one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = fake_spec("switch-held", "persistent", prepared=ref)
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


async def test_an_image_switch_fails_the_sleep_of_a_session_over_its_environment(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/sleep-failed:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = fake_spec("switch-sleep", "persistent", prepared=ref)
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
    spec = fake_spec("switch-sleep-for", "persistent", prepared=ref)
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


async def test_an_image_switch_holds_the_sleep_with_the_row_asleep_until_the_test_releases_it(
    fake_sandbox: Any,
) -> None:
    environment = PreparedEnvironment(image="fake-switch/sleep-held:held-sleep", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = fake_spec("switch-sleep-held", "persistent", prepared=ref)
    session = await fake_sandbox.create_session(spec)
    try:
        sleeping = asyncio.ensure_future(fake_sandbox.sleep_session(session.id))

        async def sleep_held() -> bool:
            assert not sleeping.done(), "the held sleep ended before the test released it"
            return act_held(fake_sandbox.root, "held-sleep")

        await wait_for_async(
            sleep_held, deadline=10.0, interval=0.05, message="the provider never marked its held sleep"
        )
        assert (await fake_sandbox.session_ledger.read_row(session.id)).state == "asleep"
        assert not sleeping.done()
        release_held(fake_sandbox.root, "held-sleep")
        await asyncio.wait_for(sleeping, timeout=10)
        assert not act_held(fake_sandbox.root, "held-sleep")
    finally:
        await fake_sandbox.destroy_session(session.id)


async def test_an_image_switch_holds_a_read_of_its_one_file_open_and_serves_it(fake_sandbox: Any) -> None:
    environment = PreparedEnvironment(image="fake-switch/get-held:one", home_path=_HOME)
    ref = await fake_sandbox.prepare_environment(environment)
    spec = fake_spec("switch-get", "persistent", prepared=ref)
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
    spec = fake_spec(f"switch-{tag}", "persistent", prepared=ref)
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
    session = await fake_sandbox.create_session(fake_spec("readings"))
    try:
        info = await session.info()
        assert (info.cpu.value, info.cpu.reason) == (None, "a host process is uncapped")
        assert (info.memory.value, info.memory.reason) == (None, "a host process is uncapped")
    finally:
        await session.destroy()


@pytest.mark.parametrize(
    ("facet", "refusal"),
    [
        (
            {"network": "internal"},
            "the internal tier needs TAI_SANDBOX_INTERNAL_CIDRS: the deployment's private network is not stated",
        ),
        ({"isolation": "container"}, "this provider does not reach the isolation container"),
        ({"cpu": 1.0}, "this provider does not enforce the resource caps cpu"),
        ({"memory_mb": 64}, "this provider does not enforce the resource caps memory_mb"),
    ],
)
async def test_a_facet_a_host_process_cannot_honour_is_refused_and_nothing_is_made(
    fake_sandbox: Any, facet: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(SandboxSpecRejectedError) as refused:
        await fake_sandbox.create_session(fake_spec("facet", "persistent").model_copy(update=facet))
    assert str(refused.value) == refusal
    assert (fake_sandbox.compute_dirs("facet"), await fake_sandbox.list_sessions()) == ([], [])
    assert not os.path.exists(fake_sandbox.workspace_disk("facet"))


async def test_a_none_spec_is_taken(fake_sandbox: Any) -> None:
    spec = fake_spec("tier-none", network="none")
    session = await fake_sandbox.create_session(spec)
    try:
        assert (await session.info()).state == "running"
    finally:
        await session.destroy()


async def test_an_egress_session_under_an_allow_list_records_the_list_s_reach_alone(fake_sandbox: Any) -> None:
    with overridden_settings(fake_sandbox, egress_allow=["203.0.113.0/24"]):
        await apply_reach(fake_sandbox, dict)
        session = await fake_sandbox.create_session(fake_spec("allow-list"))
    try:
        (record,) = compute_records(fake_sandbox.root, "allow-list")
        rules = rules_of_field(record.fields[RULES_FIELD])
        assert verdict(rules, "203.0.113.9", 443, "tcp") == "ACCEPT"
        assert verdict(rules, "8.8.8.8", 443, "tcp") == "DROP"
    finally:
        await session.destroy()


async def test_an_apply_during_a_create_s_holder_start_rewrites_the_create_s_list_and_keeps_its_holder(
    fake_sandbox: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fixture_module()
    holding, released = asyncio.Event(), asyncio.Event()
    start_holder = module.start_holder

    async def _held_start(*args: Any, **kwargs: Any) -> Any:
        holding.set()
        await released.wait()
        return await start_holder(*args, **kwargs)

    monkeypatch.setattr(module, "start_holder", _held_start)
    creating = asyncio.create_task(fake_sandbox.create_session(fake_spec("raced")))
    await holding.wait()
    with overridden_settings(fake_sandbox, egress_allow=["203.0.113.0/24"]):
        applying = asyncio.create_task(apply_reach(fake_sandbox, dict))
        released.set()
        session = await creating
        try:
            assert await applying == []
            (record,) = compute_records(fake_sandbox.root, "raced")
            ref = (await fake_sandbox.read_session(session.id)).provider_ref
            assert record.holder == compute_holder(ref)
            assert verdict(rules_of_field(record.fields[RULES_FIELD]), "8.8.8.8", 443, "tcp") == "DROP"
        finally:
            await session.destroy()


async def test_an_apply_rewrites_every_running_session_s_list_and_keeps_its_way_hosts(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(fake_spec("applied"))
    try:
        (before,) = compute_records(fake_sandbox.root, "applied")
        assert verdict(rules_of_field(before.fields[RULES_FIELD]), "8.8.8.8", 443, "tcp") == "ACCEPT"
        with overridden_settings(fake_sandbox, egress_allow=["203.0.113.0/24"]):
            assert await apply_reach(fake_sandbox, dict) == []
        (after,) = compute_records(fake_sandbox.root, "applied")
        assert verdict(rules_of_field(after.fields[RULES_FIELD]), "8.8.8.8", 443, "tcp") == "DROP"
        assert (after.markers, after.holder) == (before.markers, before.holder)
        assert (await session.info()).state == "running"
    finally:
        await session.destroy()


async def test_a_session_with_no_ttl_is_never_reaped(fake_sandbox: Any) -> None:
    session = await fake_sandbox.create_session(fake_spec("no-ttl", ttl_seconds=None))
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


def _runtime_over(tmp_path: Path) -> FakeSandboxSession:
    """A runtime session of the fake over a workspace and a home under ``tmp_path``, with no ledger behind it."""
    compute = tmp_path / "compute"
    (compute / "ws").mkdir(parents=True)
    (compute / "home").mkdir()
    facts = SessionFacts(workspace_path=str(compute / "ws"), fields={"home_path": str(compute / "home"), "image": None})
    module = fixture_module()
    return module.FakeSandboxSession(
        sandbox=module.FakeSandbox(root=str(tmp_path / "sandbox-fake")),
        session_id=str(compute),
        facts=facts,
        processes=ComputeProcesses(str(compute)),
    )


@pytest.mark.parametrize(("kind", "data"), [("file", b"mine"), ("fifo", None)], ids=["file", "fifo"])
async def test_a_directory_put_lays_a_member_that_is_no_directory_in_place_of_the_link_at_its_name(
    tmp_path: Path, kind: str, data: bytes | None
) -> None:
    runtime = _runtime_over(tmp_path)
    workspace = Path(runtime.workspace_path)
    beside = tmp_path / "beside"
    beside.mkdir()
    (workspace / "out").symlink_to(beside / "secret")
    stream = tar_of((kind, "out", data))

    async def _stat(path: str) -> Any:
        return stat_host_path(path)

    await check_tar_members(tar_members(stream), path=str(workspace), root=str(workspace), stat=_stat)
    await runtime._put_directory(str(workspace), stream, existing_directory=str(workspace))
    landed = workspace / "out"
    assert not landed.is_symlink()
    if kind == "file":
        assert landed.read_bytes() == b"mine"
    else:
        assert landed.is_fifo()
    assert os.listdir(beside) == []
