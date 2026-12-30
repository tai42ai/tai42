"""The prepared environments: a directory per key, filled in a preparation namespace, mounted in each session on it.

On the stand-in tools of :mod:`fake_host`, its ``python3`` and ``npm`` first on the sessions' ``PATH``.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from ipaddress import ip_network
from pathlib import Path

import pytest
from tai42_contract.sandbox import (
    PreparedEnvironment,
    PreparedEnvironmentPackages,
    PreparedEnvironmentRef,
    SandboxError,
    SandboxRefusedError,
)
from tai42_kit.process_testing import process_has_ended
from tai42_kit.sandbox import (
    ClaimLostError,
    EnvironmentMarkers,
    ListedCompute,
    ListedEnvironment,
    ReadyEnvironment,
    compute_directory_of,
    put_reach_in_force,
)
from tai42_kit.sandbox.closed_directory_testing import make_unwritable_directory
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import poll_until

from tai42_sandbox_local import provider
from tai42_sandbox_local.computes import HostComputes
from tai42_sandbox_local.environments import HostEnvironments
from tai42_sandbox_local.holder import HolderPlan, RuleLists
from tai42_sandbox_local.host_tools import find_host_tools
from tai42_sandbox_local.network import rule_lists, write_rule_lists
from tai42_sandbox_local.provider import LocalSandbox
from tai42_sandbox_local.session_root import DiskMount

from .conftest import all_ended, create_compute, session_row, session_spec
from .fake_host import FakeHost

_NO_REACH = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())

# Three keys as the platform makes them, each a digest.
K1, K2, K3 = (f"sha256:{digit * 64}" for digit in "123")


@pytest.fixture(autouse=True)
def _stand_ins_first(stand_in_path: str) -> None:
    """The stand-in ``python3`` and ``npm`` first on the ``PATH`` the provider runs commands on."""


def _definition(*, pip: list[str] | None = None, npm: list[str] | None = None) -> PreparedEnvironment:
    return PreparedEnvironment(
        base_image="host",
        packages=PreparedEnvironmentPackages(pip=pip or [], npm=npm or []),
        home_path="/home/user",
    )


def _environment(root: Path, cache_key: str = K1) -> Path:
    return root.resolve() / ".tai-env" / cache_key.removeprefix("sha256:")


def _preparations(root: Path) -> list[str]:
    directory = root / ".tai-prepare"
    return sorted(path.name for path in directory.iterdir()) if directory.exists() else []


def _plans(fake_host: FakeHost) -> list[HolderPlan]:
    return [HolderPlan.from_argument(call[-1]) for call in fake_host.unshare_calls()]


@pytest.fixture
def written_rules(monkeypatch: pytest.MonkeyPatch) -> list[RuleLists]:
    """Every rule list a holder's door is given, in order."""
    written: list[RuleLists] = []
    write = write_rule_lists

    async def recording(directory: Path, lists: RuleLists, *, owner: str) -> None:
        written.append(lists)
        await write(directory, lists, owner=owner)

    monkeypatch.setattr(provider, "write_rule_lists", recording)
    return written


# -- the prepare ----------------------------------------------------------------------


async def test_a_prepare_installs_each_list_in_a_preparation_namespace_on_the_egress_tier_ended_after(
    sandbox: LocalSandbox,
    local_root: Path,
    fake_host: FakeHost,
    stand_in_path: str,
    written_rules: list[RuleLists],
) -> None:
    ready = await sandbox._prepare_environment(
        _definition(pip=["alpha"], npm=["beta"]), K1, no_claim_to_lose, isolation="none"
    )

    environment = _environment(local_root)
    assert ready == ReadyEnvironment(mount=str(environment), provider_ref={"dir": str(environment)})
    assert (environment / "venv" / "bin" / "alpha").is_file()
    assert (environment / "node" / "bin" / "beta").is_file()
    [plan] = _plans(fake_host)
    assert plan.root.disks == (DiskMount(str(environment), str(environment)),)
    assert Path(plan.compute_directory).parent == local_root.resolve() / ".tai-prepare"
    assert Path(plan.compute_directory).name.startswith(f"{K1}.")
    assert written_rules == [rule_lists("egress", way_hosts=(), internal_cidrs=(), reach=_NO_REACH)]
    made, layered = fake_host.python_calls()
    assert made == {
        "argv": ["-m", "venv", "--system-site-packages", str(environment / "venv")],
        "cwd": str(environment),
        "path": stand_in_path,
    }
    assert layered == {
        "argv": ["-c", layered["argv"][1], str(environment / "venv")],
        "cwd": str(environment),
        "path": stand_in_path,
    }
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_base_path_holding_the_install_programs_alone_prepares_both_lists(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_LOCAL_BASE_PATH", str(fake_host.bin))
    reset_all_settings()

    await sandbox._prepare_environment(_definition(pip=["alpha"], npm=["beta"]), K1, no_claim_to_lose, isolation="none")

    environment = _environment(local_root)
    assert (environment / "venv" / "bin" / "alpha").is_file()
    assert (environment / "node" / "bin" / "beta").is_file()
    venv = str(environment / "venv")
    assert fake_host.pip_calls() == [
        {"argv": ["-m", "pip", "install", "--no-user", "--prefix", venv, "--target", "", "alpha"], "nousersite": "1"}
    ]
    await all_ended(fake_host.holder_pids())


async def test_a_definition_with_no_package_is_an_empty_directory_with_no_namespace(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    ready = await sandbox._prepare_environment(_definition(), K1, no_claim_to_lose, isolation="none")

    environment = _environment(local_root)
    assert ready == ReadyEnvironment(mount=str(environment), provider_ref={"dir": str(environment)})
    assert list(environment.iterdir()) == []
    assert fake_host.unshare_calls() == []


async def test_a_prepare_removes_a_tree_and_a_stopped_preparer_standing_under_the_key_after_a_renewal(
    sandbox: LocalSandbox,
    local_root: Path,
    fake_host: FakeHost,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = local_root.resolve()
    stopped = await _held_preparation(sandbox, root, K1)
    stopped_pid = fake_host.holder_pids()[-1]
    unheld = await HostComputes(root).make(EnvironmentMarkers(cache_key=K1))
    other = await HostComputes(root).make(EnvironmentMarkers(cache_key=K2))
    environment = _environment(local_root)
    (environment / "venv" / "lib" / "alpha-1.0.dist-info").mkdir(parents=True)
    (environment / "venv" / "lib" / "alpha-1.0.dist-info" / "METADATA").write_text("Name: alpha\n")
    standing_at_the_renewal: list[bool] = []

    async def renew() -> None:
        standing_at_the_renewal.append(environment.is_dir() and stopped.is_dir() and unheld.is_dir())

    with caplog.at_level(logging.WARNING, logger=provider.__name__):
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, renew, isolation="none")

    assert standing_at_the_renewal[0] is True
    assert not stopped.exists()
    assert not unheld.exists()
    assert process_has_ended(stopped_pid)
    assert other.is_dir()
    assert sorted(path.name for path in (environment / "venv").iterdir()) == ["bin"]
    assert (environment / "venv" / "bin" / "alpha").is_file()
    assert sorted(caplog.messages) == sorted(
        f"removed {path}, left under the name of the prepared environment {K1}"
        for path in (stopped, unheld, environment)
    )


async def test_a_prepare_renews_its_claim_before_each_command_and_for_no_removal_where_nothing_stands(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    renewals: list[str] = []

    async def renew() -> None:
        renewals.append("renewed")

    await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, renew, isolation="none")
    assert renewals == ["renewed", "renewed", "renewed"]


@pytest.mark.parametrize(
    "stop",
    [ClaimLostError("the claim of the prepare was lost at its renewal"), asyncio.CancelledError()],
    ids=["claim-taken", "cancelled"],
)
async def test_a_preparer_stopped_at_its_renewal_removes_nothing_standing_under_the_key(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, stop: BaseException
) -> None:
    environment = _environment(local_root)
    environment.mkdir(parents=True)
    (environment / "kept").write_text("kept")

    async def renew() -> None:
        raise stop

    with pytest.raises(type(stop)) as stopped:
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, renew, isolation="none")
    assert stopped.value is stop
    assert (environment / "kept").read_text() == "kept"
    assert fake_host.unshare_calls() == []


async def test_a_command_that_fails_fails_the_prepare_with_its_stderr_and_nothing_is_left(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    environment = _environment(local_root)
    venv = environment / "venv"
    install = f"{venv / 'bin' / 'python3'} -m pip install --no-user --prefix {venv} --target ''"
    failure = f"^the prepare's command {install} broken exited 1: ERROR: no matching distribution found for broken$"
    with pytest.raises(SandboxError, match=failure):
        await sandbox._prepare_environment(_definition(pip=["broken"]), K1, no_claim_to_lose, isolation="none")
    assert not environment.exists()
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_holder_that_fails_a_prepare_is_named_by_the_preparation_s_key(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    fake_host.fail("iptables")
    with pytest.raises(SandboxError) as failed:
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, no_claim_to_lose, isolation="none")
    assert str(failed.value).startswith(
        "the local provider could not write the namespace's rules: "
        f"the namespace holder of the preparation of {K1} could not apply the rules: "
    )
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


async def _kept_by_the_host(*args: object) -> list[Path]:
    raise SandboxError("the host kept it")


async def test_a_preparation_that_cannot_be_ended_after_a_failed_command_is_noted_on_the_failure(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider, "end_compute", _kept_by_the_host)
    with pytest.raises(SandboxError, match=" broken exited 1: ") as raised:
        await sandbox._prepare_environment(_definition(pip=["broken"]), K1, no_claim_to_lose, isolation="none")
    assert raised.value.__notes__ == ["the host kept it"]
    assert not _environment(local_root).exists()
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_tree_that_cannot_be_removed_after_a_failed_prepare_is_noted_on_the_failure(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(HostEnvironments, "remove", _kept_by_the_host)
        with pytest.raises(SandboxError, match=" broken exited 1: ") as raised:
            await sandbox._prepare_environment(_definition(pip=["broken"]), K1, no_claim_to_lose, isolation="none")
    assert raised.value.__notes__ == ["the host kept it"]
    assert _environment(local_root).is_dir()
    await sandbox._remove_environment(K1)
    await all_ended(fake_host.holder_pids())


async def test_a_command_the_host_lacks_fails_the_prepare_with_what_was_said_of_it(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "no-tools").mkdir()
    monkeypatch.setenv("SANDBOX_LOCAL_BASE_PATH", str(tmp_path / "no-tools"))
    reset_all_settings()
    lacking = "exited 127: setpriv: failed to execute python3: No such file or directory"
    with pytest.raises(
        SandboxError, match=rf"^the prepare's command python3 -m venv --system-site-packages \S+ {lacking}$"
    ):
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, no_claim_to_lose, isolation="none")
    assert not _environment(local_root).exists()
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_prepare_whose_reach_lacks_an_entry_it_needs_is_refused_in_the_lock_with_nothing_left(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    unbuilt = ReachEntry("pypi.org", error="pypi.org did not resolve")
    put_reach_in_force(ReachPolicy(allow_list=(unbuilt,), engine_hosts=(), unread_kinds=()))
    with pytest.raises(SandboxRefusedError, match=r"pypi\.org did not resolve"):
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, no_claim_to_lose, isolation="none")
    assert fake_host.python_calls() == []
    assert not _environment(local_root).exists()
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_tool_the_host_lacks_is_refused_at_the_head_of_the_prepare_with_nothing_made(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    (fake_host.bin / "pasta").unlink()
    with pytest.raises(SandboxRefusedError, match=r"^the local provider needs pasta on the host for the egress tier$"):
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, no_claim_to_lose, isolation="none")
    assert list(local_root.iterdir()) == []
    assert fake_host.unshare_calls() == []


async def test_a_prepare_cancelled_during_a_command_kills_it_and_leaves_nothing(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    prepare = asyncio.create_task(
        sandbox._prepare_environment(_definition(pip=["hanging"]), K1, no_claim_to_lose, isolation="none")
    )
    await poll_until(lambda: fake_host.hanging_install() is not None)
    prepare.cancel()
    with pytest.raises(asyncio.CancelledError):
        await prepare
    hanging = fake_host.hanging_install()
    assert hanging is not None
    await all_ended([hanging, *fake_host.holder_pids()])
    assert not _environment(local_root).exists()
    assert _preparations(local_root) == []


async def test_a_claim_lost_between_two_commands_runs_no_more_and_leaves_nothing(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    lost = ClaimLostError("the claim of the prepare was lost at its renewal")
    renewals: list[str] = []

    async def renew() -> None:
        renewals.append("renewed")
        if len(renewals) == 2:
            raise lost

    with pytest.raises(ClaimLostError) as raised:
        await sandbox._prepare_environment(_definition(pip=["alpha"]), K1, renew, isolation="none")
    assert raised.value is lost
    assert not _environment(local_root).exists()
    assert _preparations(local_root) == []
    await all_ended(fake_host.holder_pids())


# -- the removal and the listing ------------------------------------------------------


async def test_the_removal_ends_every_preparation_of_the_key_and_its_tree_and_keeps_another_key_s(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    root = local_root.resolve()
    held = await _held_preparation(sandbox, root, K1)
    held_pid = fake_host.holder_pids()[-1]
    unheld = await HostComputes(root).make(EnvironmentMarkers(cache_key=K1))
    other = await HostComputes(root).make(EnvironmentMarkers(cache_key=K2))
    _environment(local_root).mkdir(parents=True)
    _environment(local_root, K2).mkdir()

    await sandbox._remove_environment(K1)

    assert not held.exists()
    assert not unheld.exists()
    assert process_has_ended(held_pid)
    assert not _environment(local_root).exists()
    assert other.is_dir()
    assert _environment(local_root, K2).is_dir()
    await sandbox._remove_environment(K1)


async def test_an_environment_whose_directory_was_removed_is_prepared_again(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    definition = _definition(pip=["alpha"])
    ref = await sandbox.prepare_environment(definition)
    environment = _environment(local_root, ref.cache_key)
    shutil.rmtree(environment)

    assert await sandbox.prepare_environment(definition) == ref

    assert (environment / "venv" / "bin" / "alpha").is_file()


async def test_the_removal_of_a_tree_holding_a_directory_its_owner_cannot_write_removes_it(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    make_unwritable_directory(_environment(local_root) / "lib" / "pkg")

    await sandbox._remove_environment(K1)

    assert not _environment(local_root).exists()


async def test_a_reload_writes_the_held_session_and_no_held_preparation(
    sandbox: LocalSandbox, local_root: Path, written_rules: list[RuleLists]
) -> None:
    preparation = await _held_preparation(sandbox, local_root.resolve(), K1)
    session = await create_compute(sandbox, session_row(network="none"))
    written_rules.clear()
    engine = ReachPolicy((), (ReachEntry("engine", (ip_network("10.1.2.3/32"),)),), ())

    assert await sandbox._apply_reach_policy(engine) == []

    assert written_rules == [rule_lists("none", way_hosts=("192.0.2.7",), internal_cidrs=(), reach=engine)]
    preparation_rules = rule_lists("egress", way_hosts=(), internal_cidrs=(), reach=_NO_REACH)
    assert (preparation / "rules.v4").read_text() == preparation_rules.v4
    await sandbox._destroy_compute(session)
    await sandbox._remove_environment(K1)


async def test_the_listing_names_each_preparation_and_each_environment_beside_the_computes(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    root = local_root.resolve()
    await _held_preparation(sandbox, root, K1)
    await HostComputes(root).make(EnvironmentMarkers(cache_key=K2))
    _environment(local_root, K3).mkdir(parents=True)
    session = await create_compute(sandbox)

    listed = await sandbox._list_objects()

    assert sorted(item.cache_key for item in listed if isinstance(item, ListedEnvironment)) == [K1, K2, K3]
    assert [item.provider_ref for item in listed if isinstance(item, ListedCompute)] == [session]
    for cache_key in (K1, K2, K3):
        await sandbox._remove_environment(cache_key)
    assert [type(item) for item in await sandbox._list_objects()] == [ListedCompute]
    await sandbox._destroy_compute(session)


# -- a session on an environment ------------------------------------------------------


async def test_a_session_on_an_environment_mounts_its_directory_read_only_at_its_own_path(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    environment = _environment(local_root)
    (environment / "venv" / "bin").mkdir(parents=True)
    ready = ReadyEnvironment(mount=str(environment), provider_ref={"dir": str(environment)})
    row = session_row()
    spec = session_spec()
    ref = await sandbox._create_compute(row, spec, (), ready, no_claim_to_lose)

    assert _plans(fake_host)[-1].root.disks[-1] == DiskMount(str(environment), str(environment), read_only=True)
    session = await sandbox._session(ref, row)
    found = await session._exec(
        ["ls", str(environment / "venv")], cwd="/workspace", timeout_seconds=30, max_output_bytes=1024
    )
    assert (found.exit_code, found.stdout) == (0, "bin\n")
    await sandbox._destroy_compute(ref)


async def test_an_environment_naming_no_directory_fails_the_create_with_nothing_made(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    foreign = ReadyEnvironment(mount="/opt/tai-env", provider_ref={"image": "tai-env:k1"})
    with pytest.raises(SandboxError, match="names no directory of this provider"):
        await sandbox._create_compute(session_row(), session_spec(), (), foreign, no_claim_to_lose)
    assert _preparations(local_root) == []
    assert fake_host.unshare_calls() == []


async def test_a_package_of_a_prepared_environment_is_found_on_path_in_a_session_on_it(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    definition = _definition(pip=["alpha"], npm=["beta"])
    ref = await sandbox.prepare_environment(definition)
    assert isinstance(ref, PreparedEnvironmentRef)
    spec = session_spec(image=None, prepared_environment=ref)
    session = await sandbox.create_session(spec)
    try:
        for probe in ("alpha", "beta"):
            found = await session.exec(["sh", "-c", f"command -v {probe}"], timeout_seconds=30)
            assert found.exit_code == 0, found.stderr
            assert found.stdout.startswith(str(_environment(local_root, definition.cache_key)))
    finally:
        await session.destroy()


async def _held_preparation(sandbox: LocalSandbox, root: Path, cache_key: str) -> Path:
    """A preparation of ``cache_key`` whose holder stands, as one a preparer that stopped left."""
    ref = await sandbox._bring_up(
        HostComputes(root),
        find_host_tools("egress"),
        EnvironmentMarkers(cache_key=cache_key),
        disks=lambda _compute: (),
        tier="egress",
        way_hosts=(),
        check=lambda _reach: None,
    )
    return compute_directory_of(ref)
