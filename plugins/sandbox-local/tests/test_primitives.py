"""The provider's own primitives, driven without the kit's verbs: the disks, the compute and its holder, the runtime
session any worker builds of it, its end and the listing, on the stand-in tools of :mod:`fake_host`."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import signal
from ipaddress import ip_network
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.sandbox import (
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxNetwork,
    SandboxRefusedError,
    SandboxResourceReading,
    SandboxStreamChunk,
    SandboxStreamExit,
)
from tai42_kit.process_testing import process_has_ended
from tai42_kit.sandbox import (
    ClaimLostError,
    ComputeMarkers,
    ListedCompute,
    ProviderRef,
    SandboxDiskGoneError,
    compute_directory_of,
    holder_start,
    host_compute_record,
    put_reach_in_force,
    write_compute_record,
)
from tai42_kit.sandbox.closed_directory_testing import make_unwritable_directory
from tai42_kit.sandbox.host_tree_removal import remove_host_tree
from tai42_kit.sandbox.network import ReachEntry, ReachPolicy
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until, poll_until_blocking

from tai42_sandbox_local import provider
from tai42_sandbox_local.computes import HostComputes, end_compute, record_holder
from tai42_sandbox_local.holder import HolderPlan
from tai42_sandbox_local.host_tools import find_host_tools
from tai42_sandbox_local.network import RESOLVER, pasta_argv, rule_lists
from tai42_sandbox_local.provider import LocalSandbox
from tai42_sandbox_local.session_root import DiskMount, RootPlan
from tai42_sandbox_local.sessions import LocalSandboxSession

from .conftest import (
    all_ended,
    create_compute,
    local_sandbox,
    session_row,
    session_spec,
)
from .fake_host import FakeHost

_NO_REACH = ReachPolicy(allow_list=(), engine_hosts=(), unread_kinds=())


def _computes_left(root: Path) -> list[str]:
    control = root / ".tai-sandbox"
    return sorted(path.name for path in control.iterdir() if path.is_dir()) if control.exists() else []


def _plan(fake_host: FakeHost) -> HolderPlan:
    return HolderPlan.from_argument(fake_host.unshare_calls()[-1][-1])


# -- the facets ------------------------------------------------------------------


async def test_the_capabilities_are_the_three_tiers_and_their_reach_and_a_directory_environment_with_no_cap(
    sandbox: LocalSandbox,
) -> None:
    offered = await sandbox.capabilities()
    assert offered.tiers == {"none", "internal", "egress"}
    assert (offered.egress_allow_list, offered.internal_cidrs, offered.isolation) == (True, True, {"none"})
    assert (offered.caps, offered.create_env) == (False, True)
    assert offered.environment == SandboxEnvironmentCapability(form="directory")


async def test_a_compute_reads_as_capped_by_nothing(sandbox: LocalSandbox) -> None:
    reading = SandboxResourceReading(reason="the local provider caps nothing")
    assert await sandbox._describe_compute({"dir": "/nowhere"}) == (reading, reading)


# -- the durable disks -------------------------------------------------------------


async def test_the_two_disks_are_made_once_and_removed_together(sandbox: LocalSandbox, local_root: Path) -> None:
    spec = session_spec(durability="persistent")
    await sandbox._ensure_disks("ws", spec)
    workspace, home = local_root / "tai-sbx.ws.workspace", local_root / "tai-sbx.ws.home"
    (workspace / "kept.txt").write_bytes(b"kept")
    await sandbox._ensure_disks("ws", spec)
    assert (workspace / "kept.txt").read_bytes() == b"kept"
    assert sorted(path.name for path in local_root.iterdir()) == ["tai-sbx.ws.home", "tai-sbx.ws.workspace"]
    assert home.is_dir()

    await sandbox._remove_disks("ws")
    assert list(local_root.iterdir()) == []
    await sandbox._remove_disks("ws")


@pytest.mark.parametrize("stood", [False, True])
async def test_a_home_disk_that_cannot_be_made_removes_the_workspace_this_call_made_alone(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch, stood: bool
) -> None:
    workspace = local_root / "tai-sbx.ws.workspace"
    if stood:
        workspace.mkdir()
    made = os.mkdir

    def mkdir(path: Any, mode: int = 0o777) -> None:
        if str(path).endswith(".home"):
            raise OSError("no space")
        made(path, mode)

    monkeypatch.setattr(os, "mkdir", mkdir)
    with pytest.raises(SandboxError, match=r"^the home disk .*tai-sbx\.ws\.home cannot be made: no space$"):
        await sandbox._ensure_disks("ws", session_spec(durability="persistent"))
    assert workspace.exists() is stood


def _kept_by_the_host(path: Path) -> None:
    raise OSError(f"the host kept {path.name}")


async def test_a_disk_made_for_a_failed_make_that_cannot_be_removed_is_noted_on_the_failure(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = os.mkdir

    def mkdir(path: Any, mode: int = 0o777) -> None:
        if str(path).endswith(".home"):
            raise OSError("no space")
        made(path, mode)

    monkeypatch.setattr(os, "mkdir", mkdir)
    monkeypatch.setattr(provider, "remove_host_tree", _kept_by_the_host)
    with pytest.raises(SandboxError, match=r"tai-sbx\.ws\.home cannot be made: no space") as raised:
        await sandbox._ensure_disks("ws", session_spec(durability="persistent"))
    workspace = local_root.resolve() / "tai-sbx.ws.workspace"
    left = SandboxError(f"{workspace} cannot be removed: the host kept tai-sbx.ws.workspace")
    assert raised.value.__notes__ == [f"the removal of the half-made disks of workspace ws failed: {left!r}"]


async def test_two_disks_that_cannot_be_removed_raise_the_first_with_the_second_noted(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sandbox._ensure_disks("ws", session_spec(durability="persistent"))
    monkeypatch.setattr(provider, "remove_host_tree", _kept_by_the_host)
    with pytest.raises(SandboxError, match=r"tai-sbx\.ws\.workspace cannot be removed: ") as raised:
        await sandbox._remove_disks("ws")
    home = local_root.resolve() / "tai-sbx.ws.home"
    left = SandboxError(f"{home} cannot be removed: the host kept tai-sbx.ws.home")
    assert raised.value.__notes__ == [f"also failed: {left!r}"]


async def test_a_disk_that_cannot_be_removed_is_named_and_the_other_removed(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sandbox._ensure_disks("ws", session_spec(durability="persistent"))

    def remove_all_but_the_workspace(path: Path) -> None:
        if path.name.endswith(".workspace"):
            raise PermissionError("held")
        remove_host_tree(path)

    monkeypatch.setattr(provider, "remove_host_tree", remove_all_but_the_workspace)
    with pytest.raises(SandboxError, match=r"tai-sbx\.ws\.workspace cannot be removed: held"):
        await sandbox._remove_disks("ws")
    assert [path.name for path in local_root.iterdir()] == ["tai-sbx.ws.workspace"]


@pytest.mark.parametrize("disk", ["workspace", "home"])
async def test_a_disk_holding_a_directory_its_owner_cannot_write_is_removed(
    sandbox: LocalSandbox, local_root: Path, disk: str
) -> None:
    await sandbox._ensure_disks("ws", session_spec(durability="persistent"))
    make_unwritable_directory(local_root / f"tai-sbx.ws.{disk}" / "go" / "pkg" / "mod" / "m@v1")

    await sandbox._remove_disks("ws")

    assert list(local_root.iterdir()) == []


# -- the host's tools --------------------------------------------------------------


@pytest.mark.parametrize("tier", ["none", "internal", "egress"])
async def test_a_tool_the_host_lacks_is_refused_at_the_head_of_both_creates_with_nothing_made(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, tier: SandboxNetwork
) -> None:
    (fake_host.bin / "pasta").unlink()
    refusal = f"^the local provider needs pasta on the host for the {tier} tier$"
    with pytest.raises(SandboxRefusedError, match=refusal):
        await sandbox._ensure_disks("ws", session_spec(durability="persistent", network=tier))
    with pytest.raises(SandboxRefusedError, match=refusal):
        await create_compute(sandbox, session_row(network=tier))
    assert list(local_root.iterdir()) == []
    assert fake_host.unshare_calls() == []


# -- the compute -------------------------------------------------------------------


@pytest.mark.parametrize("tier", ["none", "internal", "egress"])
async def test_a_compute_is_a_kept_holder_with_pasta_attached_and_its_tier_s_rules(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, tier: SandboxNetwork
) -> None:
    ref = await create_compute(sandbox, session_row(network=tier))

    directory = compute_directory_of(ref)
    [pid] = fake_host.holder_pids()
    assert ref["holder_pid"] == pid
    assert ref["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert directory.parent == local_root.resolve() / ".tai-sandbox"
    assert directory.name.startswith("ws.")
    record = json.loads((directory / "compute.json").read_text())
    assert record["markers"] == {
        "kind": "compute",
        "workspace_key": "ws",
        "row_id": "sbx-ws",
        "durability": "ephemeral",
        "network": tier,
        "way_hosts": ["192.0.2.7"],
    }
    assert record["holder"] == {"pid": pid, "start_time": ref["holder_start"]}
    assert record["fields"] == {}
    [unshare] = fake_host.unshare_calls()
    assert unshare[: unshare.index("--")] == [
        "--user",
        "--map-current-user",
        "--keep-caps",
        "--net",
        "--mount",
        "--pid",
        "--fork",
        "--kill-child",
        "--mount-proc",
    ]
    assert fake_host.pasta_calls() == [pasta_argv(str(fake_host.bin / "pasta"), pid)[1:]]
    lists = rule_lists(tier, way_hosts=("192.0.2.7",), internal_cidrs=(), reach=_NO_REACH)
    assert (directory / "rules.v4").read_text() == lists.v4
    assert (directory / "rules.v6").read_text() == lists.v6
    assert not process_has_ended(pid)
    await sandbox._destroy_compute(ref)


async def test_an_ephemeral_session_s_disks_are_in_its_compute_directory_and_the_provider_s_root_is_hidden(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    ref = await create_compute(sandbox, home_path="/home/someone")
    directory = compute_directory_of(ref)
    tools = fake_host.bin
    assert _plan(fake_host) == HolderPlan(
        compute_directory=str(directory),
        root=RootPlan(
            mount_point=str(directory / "root"),
            hidden=str(local_root.resolve()),
            disks=(
                DiskMount(str(directory / "scratch" / "workspace"), "/workspace"),
                DiskMount(str(directory / "scratch" / "home"), "/home/someone"),
            ),
            resolver=RESOLVER,
        ),
        ip=str(tools / "ip"),
        pivot_root=str(tools / "pivot_root"),
        iptables_restore=str(tools / "iptables-restore"),
        ip6tables_restore=str(tools / "ip6tables-restore"),
    )
    assert (directory / "scratch" / "workspace").is_dir()
    assert (directory / "scratch" / "home").is_dir()
    await sandbox._destroy_compute(ref)


async def test_a_persistent_session_comes_up_over_the_key_s_two_disks(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    await sandbox._ensure_disks("ws", session_spec(durability="persistent"))
    ref = await create_compute(sandbox, session_row(durability="persistent"))
    root = local_root.resolve()
    assert _plan(fake_host).root.disks == (
        DiskMount(str(root / "tai-sbx.ws.workspace"), "/workspace"),
        DiskMount(str(root / "tai-sbx.ws.home"), "/home/user"),
    )
    assert not (compute_directory_of(ref) / "scratch").exists()
    assert await sandbox._destroy_compute(ref) is True
    assert sorted(path.name for path in root.iterdir()) == [".tai-sandbox", "tai-sbx.ws.home", "tai-sbx.ws.workspace"]


@pytest.mark.parametrize("gone", ["workspace", "home"])
async def test_a_persistent_session_over_a_disk_that_does_not_stand_raises_its_class_with_nothing_made(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, gone: str
) -> None:
    await sandbox._ensure_disks("ws", session_spec(durability="persistent"))
    (local_root / f"tai-sbx.ws.{gone}").rmdir()
    with pytest.raises(SandboxDiskGoneError) as raised:
        await create_compute(sandbox, session_row(durability="persistent"))
    assert raised.value.disk == gone
    assert _computes_left(local_root) == []
    assert fake_host.unshare_calls() == []


@pytest.mark.parametrize(
    ("break_it", "text"),
    [
        (
            lambda host: host.holder_reports("build the session's root: [Errno 1] Operation not permitted"),
            r"start the namespace holder: build the session's root: \[Errno 1\] Operation not permitted",
        ),
        (
            FakeHost.holder_crashes,
            "start the namespace holder: it ended with 1 before it reported: Traceback: the holder crashed",
        ),
        (
            lambda host: host.fail("pasta"),
            "attach pasta: pasta ended with 1: pasta: no network for the namespace",
        ),
        (
            lambda host: host.fail("iptables"),
            "write the namespace's rules: the namespace holder of session sbx-ws could not apply the rules: "
            "iptables-restore ended with 1: iptables-restore: line 2 failed",
        ),
    ],
    ids=["holder-step", "holder-crash", "pasta", "rules"],
)
async def test_a_step_that_fails_is_named_and_leaves_no_holder_and_no_compute(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, break_it: Any, text: str
) -> None:
    break_it(fake_host)
    with pytest.raises(SandboxError, match=f"^the local provider could not {text}$"):
        await create_compute(sandbox)
    assert _computes_left(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_compute_that_cannot_be_ended_after_a_failed_step_is_noted_on_the_failure(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def kept(_ref: ProviderRef) -> bool:
        raise SandboxError("the host kept it")

    fake_host.fail("pasta")
    monkeypatch.setattr(provider, "end_compute", kept)
    with pytest.raises(SandboxError, match=r"^the local provider could not attach pasta: ") as raised:
        await create_compute(sandbox)
    assert raised.value.__notes__ == ["the host kept it"]
    for compute in await HostComputes(local_root).sessions():
        await end_compute(compute.provider_ref)
    await all_ended(fake_host.holder_pids())


async def test_a_holder_that_does_not_report_in_time_is_killed_and_named(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(holder_start, "HOLDER_READY_SECONDS", 0.5)
    fake_host.holder_hangs()
    with pytest.raises(SandboxError, match=r"^the local provider could not start the namespace holder: it did not"):
        await create_compute(sandbox)
    assert _computes_left(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_create_cancelled_as_its_holder_starts_leaves_no_holder_and_no_compute(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    fake_host.holder_hangs()
    create = asyncio.create_task(create_compute(sandbox))
    await poll_until(lambda: bool(fake_host.holder_pids()))
    create.cancel()
    with pytest.raises(asyncio.CancelledError):
        await create
    assert _computes_left(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_a_holder_gone_before_it_is_kept_fails_the_create_and_nothing_is_left(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep = holder_start.StartedHolder.keep

    def keep_a_dead_one(self: holder_start.StartedHolder) -> None:
        os.kill(self.pid, 9)
        poll_until_blocking(lambda: process_has_ended(self.process.pid))
        keep(self)

    monkeypatch.setattr(holder_start.StartedHolder, "keep", keep_a_dead_one)
    with pytest.raises(SandboxError, match=r"^the local provider could not keep the namespace holder: .*Broken pipe"):
        await create_compute(sandbox)
    assert _computes_left(local_root) == []


async def test_a_create_whose_directory_a_destroy_removed_before_the_record_kills_its_holder(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def destroyed_first(directory: Path, markers: Any, holder: Any) -> ProviderRef:
        assert await end_compute({"dir": str(directory)}) is True
        return await record_holder(directory, markers, holder)

    monkeypatch.setattr(provider, "record_holder", destroyed_first)
    with pytest.raises(SandboxError, match=r"^the local provider could not record the namespace holder: "):
        await create_compute(sandbox)
    assert _computes_left(local_root) == []
    [pid] = fake_host.holder_pids()
    await all_ended([pid])


async def test_a_create_whose_reach_lacks_an_entry_it_needs_is_refused_as_itself_with_nothing_left(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost
) -> None:
    unbuilt = ReachEntry("pypi.org", error="pypi.org did not resolve")
    put_reach_in_force(ReachPolicy(allow_list=(unbuilt,), engine_hosts=(), unread_kinds=()))
    with pytest.raises(SandboxRefusedError, match=r"pypi\.org did not resolve"):
        await create_compute(sandbox)
    assert _computes_left(local_root) == []
    await all_ended(fake_host.holder_pids())


async def test_the_create_writes_the_reach_in_force_as_it_holds_the_host_s_lock(
    sandbox: LocalSandbox, fake_host: FakeHost
) -> None:
    engine = ReachPolicy((), (ReachEntry("engine", (ip_network("10.1.2.3/32"),)),), ())
    put_reach_in_force(engine)
    ref = await create_compute(sandbox, session_row(network="none"))
    lists = rule_lists("none", way_hosts=("192.0.2.7",), internal_cidrs=(), reach=engine)
    assert (compute_directory_of(ref) / "rules.v4").read_text() == lists.v4
    assert "-d 10.1.2.3/32" in lists.v4
    await sandbox._destroy_compute(ref)


# -- what stands on the key ---------------------------------------------------------


async def test_a_compute_left_on_the_key_is_ended_after_a_renewal_and_another_key_s_kept(
    sandbox: LocalSandbox, fake_host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    left = await create_compute(sandbox)
    other = await create_compute(sandbox, session_row("ws-2"))
    left_pid = left["holder_pid"]
    standing_at_the_renewal: list[bool] = []

    async def renew() -> None:
        standing_at_the_renewal.append(compute_directory_of(left).is_dir())

    with caplog.at_level(logging.WARNING):
        ref = await create_compute(sandbox, renew=renew)

    assert standing_at_the_renewal == [True]
    assert not compute_directory_of(left).exists()
    assert isinstance(left_pid, int)
    assert process_has_ended(left_pid)
    assert compute_directory_of(other).is_dir()
    assert caplog.messages == [f"ended the compute {compute_directory_of(left)} left on workspace ws"]
    for kept in (ref, other):
        await sandbox._destroy_compute(kept)


async def test_a_create_on_a_key_where_nothing_stands_makes_no_renewal(sandbox: LocalSandbox) -> None:
    async def lost() -> None:
        raise ClaimLostError("the claim of the create was lost at its renewal")

    ref = await create_compute(sandbox, renew=lost)
    await sandbox._destroy_compute(ref)


@pytest.mark.parametrize(
    "stop",
    [ClaimLostError("the claim of the create was lost at its renewal"), asyncio.CancelledError()],
    ids=["claim-taken", "cancelled"],
)
async def test_a_creator_stopped_at_its_renewal_ends_nothing_of_the_compute_standing_on_its_key(
    sandbox: LocalSandbox, local_root: Path, stop: BaseException
) -> None:
    taker_s = await create_compute(sandbox)

    async def renew() -> None:
        raise stop

    with pytest.raises(type(stop)) as stopped:
        await create_compute(sandbox, renew=renew)
    assert stopped.value is stop
    assert _computes_left(local_root) == [compute_directory_of(taker_s).name]
    await sandbox._destroy_compute(taker_s)


# -- the runtime session -----------------------------------------------------------


async def test_another_worker_s_session_of_a_compute_enters_its_holder_on_its_workspace(sandbox: LocalSandbox) -> None:
    ref = await create_compute(sandbox)
    mine, theirs = await sandbox._session(ref, session_row()), await local_sandbox()._session(ref, session_row())
    assert isinstance(mine, LocalSandboxSession)
    assert isinstance(theirs, LocalSandboxSession)
    await mine._put_file("/workspace/a.txt", b"a", existing_directory="/workspace")
    assert await theirs._get_file("/workspace/a.txt") == b"a"
    assert (compute_directory_of(ref) / "scratch" / "workspace" / "a.txt").read_bytes() == b"a"
    result = await theirs._exec(["cat", "/workspace/a.txt"], cwd="/workspace", timeout_seconds=30, max_output_bytes=10)
    assert result.stdout == "a"
    assert (theirs.workspace_path, theirs.home_path, theirs.private_dir_path) == ("/workspace", "/home/user", "/.tai42")
    await sandbox._destroy_compute(ref)


async def test_the_session_of_a_compute_with_no_holder_is_a_failure_naming_it(sandbox: LocalSandbox) -> None:
    with pytest.raises(SandboxError, match=r"^the compute /root/\.tai-sandbox/ws\.0 has no namespace holder$"):
        await sandbox._session({"dir": "/root/.tai-sandbox/ws.0"}, session_row())


# -- the end and the listing ---------------------------------------------------------


async def test_a_destroy_kills_the_holder_and_removes_the_compute_directory_once(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    ref = await create_compute(sandbox)
    pid = ref["holder_pid"]
    assert await sandbox._destroy_compute(ref) is True
    assert isinstance(pid, int)
    assert process_has_ended(pid)
    assert _computes_left(local_root) == []
    assert await sandbox._destroy_compute(ref) is False


async def test_the_destroy_of_a_compute_whose_holder_was_killed_outside_removes_its_directory(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    ref = await create_compute(sandbox)
    pid = ref["holder_pid"]
    assert isinstance(pid, int)
    os.kill(pid, 9)
    await poll_until(lambda: process_has_ended(pid))
    assert await sandbox._destroy_compute(ref) is True
    assert _computes_left(local_root) == []


async def test_the_listing_names_each_held_compute_and_removes_a_dead_one(
    sandbox: LocalSandbox, local_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ref = await create_compute(sandbox)
    dead = await create_compute(sandbox, session_row("ws-2"))
    pid = dead["holder_pid"]
    assert isinstance(pid, int)
    os.kill(pid, 9)
    await poll_until(lambda: process_has_ended(pid))

    with caplog.at_level(logging.WARNING):
        listed = await sandbox._list_objects()

    assert listed == [ListedCompute(workspace_key="ws", durability="ephemeral", row_id="sbx-ws", provider_ref=ref)]
    assert _computes_left(local_root) == [compute_directory_of(ref).name]
    assert any("ws-2" in message for message in caplog.messages)
    await sandbox._destroy_compute(ref)


async def test_a_dead_compute_the_listing_cannot_remove_is_listed_with_the_failure_and_this_worker_s_execs_in_it_end(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = await create_compute(sandbox)
    row = session_row("ws-2")
    dead = await create_compute(sandbox, row)
    runtime = await sandbox._session(dead, row)
    handle = await runtime._exec_start(
        ["sh", "-c", "echo entered; exec sleep 60"], cwd=runtime.workspace_path, timeout_seconds=60
    )
    output = handle.output
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        assert await anext(output) == SandboxStreamChunk(stream="stdout", data=b"entered\n")
    pid = dead["holder_pid"]
    assert isinstance(pid, int)
    os.kill(pid, 9)
    await poll_until(lambda: process_has_ended(pid))

    def _busy(*_: object, **__: object) -> None:
        raise OSError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(host_compute_record, "remove_host_tree", _busy)
        listed = await sandbox._list_objects()

    failures = {obj.workspace_key: obj.removal_failure for obj in listed if isinstance(obj, ListedCompute)}
    assert failures["ws"] is None
    assert str(failures["ws-2"]) == f"the compute directory {compute_directory_of(dead)} cannot be removed: busy"
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        assert [item async for item in output] == [SandboxStreamExit(exit_code=-signal.SIGKILL)]
    assert [obj.provider_ref for obj in await sandbox._list_objects() if isinstance(obj, ListedCompute)] == [kept]
    assert _computes_left(local_root) == [compute_directory_of(kept).name]
    await sandbox._destroy_compute(kept)


async def test_the_listing_is_empty_with_no_root(sandbox: LocalSandbox, local_root: Path) -> None:
    local_root.rmdir()
    assert await sandbox._list_objects() == []


# -- the reach ------------------------------------------------------------------------


async def test_a_reach_is_written_to_every_held_compute_by_its_own_tier_and_way_hosts(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    none = await create_compute(sandbox, session_row("ws", network="none"))
    egress = await create_compute(sandbox, session_row("ws-2", network="egress"))
    not_held = await HostComputes(local_root).make(
        ComputeMarkers(workspace_key="ws-3", row_id="sbx-ws-3", durability="ephemeral", network="none")
    )
    engine = ReachPolicy((), (ReachEntry("engine", (ip_network("10.1.2.3/32"),)),), ())

    assert await sandbox._apply_reach_policy(engine) == []

    tiers: tuple[tuple[ProviderRef, SandboxNetwork], ...] = ((none, "none"), (egress, "egress"))
    for ref, tier in tiers:
        directory = compute_directory_of(ref)
        expected = rule_lists(tier, way_hosts=("192.0.2.7",), internal_cidrs=(), reach=engine)
        assert (directory / "rules.v4").read_text() == expected.v4
        assert (directory / "rules.v6").read_text() == expected.v6
    assert not (not_held / "rules.v4").exists()
    for ref in (none, egress):
        await sandbox._destroy_compute(ref)


async def test_a_compute_that_does_not_take_the_reach_is_returned_by_its_row(
    sandbox: LocalSandbox, fake_host: FakeHost
) -> None:
    first = await create_compute(sandbox, session_row("ws"))
    second = await create_compute(sandbox, session_row("ws-2"))
    fake_host.fail("iptables")
    assert sorted(await sandbox._apply_reach_policy(_NO_REACH)) == ["sbx-ws", "sbx-ws-2"]
    for ref in (first, second):
        await sandbox._destroy_compute(ref)


async def test_a_holder_that_fails_a_compute_of_no_row_is_named_by_the_compute_s_directory(
    sandbox: LocalSandbox, local_root: Path, fake_host: FakeHost, caplog: pytest.LogCaptureFixture
) -> None:
    ref = await sandbox._bring_up(
        HostComputes(local_root),
        find_host_tools("none"),
        ComputeMarkers(workspace_key="ws", row_id=None, durability="ephemeral", network="none"),
        disks=lambda _compute: (),
        tier="none",
        way_hosts=(),
        check=lambda _reach: None,
    )
    fake_host.fail("iptables")
    assert await sandbox._apply_reach_policy(_NO_REACH) == []
    assert f"the namespace holder of the compute {compute_directory_of(ref)} could not apply the rules: " in caplog.text
    await sandbox._destroy_compute(ref)


@pytest.mark.parametrize("creator", ["recorded", "stopped"])
async def test_a_reload_over_a_directory_whose_creator_holds_the_host_s_lock_waits_on_it_then_writes(
    sandbox: LocalSandbox, local_root: Path, creator: str
) -> None:
    ref = await create_compute(sandbox, session_row(network="none"))
    rules = compute_directory_of(ref) / "rules.v4"
    written = rules.read_text()
    control = local_root.resolve() / ".tai-sandbox"
    engine = ReachPolicy((), (ReachEntry("engine", (ip_network("10.1.2.3/32"),)),), ())

    with (control / "lock").open("w") as creators_lock:
        fcntl.flock(creators_lock, fcntl.LOCK_EX)
        unrecorded = control / "ws-2.0a1b2c3d"
        unrecorded.mkdir()
        reload = asyncio.create_task(sandbox._apply_reach_policy(engine))
        await asyncio.sleep(0)
        assert not reload.done()
        assert rules.read_text() == written
        if creator == "recorded":
            markers = ComputeMarkers(workspace_key="ws-2", row_id="sbx-ws-2", durability="ephemeral", network="none")
            await write_compute_record(unrecorded, markers=markers, holder=None)
        fcntl.flock(creators_lock, fcntl.LOCK_UN)
        assert await asyncio.wait_for(reload, WAIT_TIMEOUT_S) == []

    expected = rule_lists("none", way_hosts=("192.0.2.7",), internal_cidrs=(), reach=engine)
    assert rules.read_text() == expected.v4
    assert unrecorded.is_dir() is (creator == "recorded")
    assert not (unrecorded / "rules.v4").exists()
    await sandbox._destroy_compute(ref)
    await end_compute({"dir": str(unrecorded)})


async def test_an_unreadable_record_fails_the_apply_before_any_write(sandbox: LocalSandbox, local_root: Path) -> None:
    ref = await create_compute(sandbox)
    rules = compute_directory_of(ref) / "rules.v4"
    written = rules.read_text()
    broken = await create_compute(sandbox, session_row("ws-2"))
    (compute_directory_of(broken) / "compute.json").write_text("{")
    engine = ReachPolicy((), (ReachEntry("engine", (ip_network("10.1.2.3/32"),)),), ())
    with pytest.raises(SandboxError):
        await sandbox._apply_reach_policy(engine)
    assert rules.read_text() == written
    await sandbox._destroy_compute(ref)
