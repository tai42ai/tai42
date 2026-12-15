"""The provider's own primitives, driven without the kit's verbs: the disks, the compute, the runtime session
any worker builds of it, and the end of every exec in it."""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
from pathlib import Path

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxActsFailedError,
    SandboxError,
    SandboxSpecRejectedError,
    SandboxStreamExit,
)
from tai42_kit.sandbox import (
    ClaimLostError,
    ClaimRenewal,
    HostExecHandle,
    ListedCompute,
    ProviderRef,
    SandboxDiskGoneError,
    compute_directory_of,
)
from tai42_kit.sandbox.conformance_harness import no_claim_to_lose
from tai42_kit.sandbox.exec_channels import (
    base_env_file,
    base_env_path,
    base_env_write_command,
    block_stdin,
    env_block,
    wrap_exec,
)
from tai42_kit.sandbox.ledger import SessionRow

from tai42_sandbox_local import provider as provider_module
from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.provider import LocalSandbox
from tai42_sandbox_local.sessions import LocalSandboxSession

from .conftest import local_sandbox, session_spec


def _row(key: str = "ws", *, durability: str = "ephemeral") -> SessionRow:
    return SessionRow(
        id=f"sbx-{key}",
        workspace_key=key,
        state="creating",
        durability=durability,  # pyright: ignore[reportArgumentType]
        state_cause=None,
        state_detail=None,
        image="host",
        cache_key=None,
        spec_digest="sha256:0",
        network="egress",
        isolation="none",
        cpu=None,
        memory_mb=None,
        home_path="/home/user",
        ttl_seconds=300,
        expires_at=None,
        created_at="2020-01-01T00:00:00+00:00",
        workspace_path=None,
        provider_ref=None,
    )


async def _compute(
    sandbox: LocalSandbox, row: SessionRow | None = None, renew: ClaimRenewal = no_claim_to_lose
) -> ProviderRef:
    row = row or _row()
    spec = session_spec(workspace_key=row.workspace_key, durability=row.durability)
    return await sandbox._make_compute(row, spec, ("192.0.2.7",), renew)


async def _runtime(sandbox: LocalSandbox, ref: ProviderRef) -> LocalSandboxSession:
    runtime = await sandbox._session(ref, _row())
    assert isinstance(runtime, LocalSandboxSession)
    return runtime


async def _start_sleep(runtime: LocalSandboxSession) -> HostExecHandle:
    handle = await runtime._exec_start(["sleep", "60"], cwd=runtime.workspace_path, timeout_seconds=60)
    assert isinstance(handle, HostExecHandle)
    return handle


async def _assert_killed(handle: HostExecHandle) -> None:
    async with asyncio.timeout(5):
        items = [item async for item in handle.output]
    assert items == [SandboxStreamExit(exit_code=-signal.SIGKILL)]


# -- the facets ------------------------------------------------------------------


async def test_the_capabilities_are_what_a_bare_host_process_honours(sandbox: LocalSandbox) -> None:
    offered = await sandbox.capabilities()
    assert (offered.tiers, offered.isolation) == ({"egress"}, {"none"})
    assert (offered.egress_allow_list, offered.caps, offered.environment) == (False, False, None)
    assert offered.create_env is True


async def test_both_creating_primitives_refuse_a_home_before_anything_is_made(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    spec = session_spec(durability="persistent")
    with pytest.raises(SandboxSpecRejectedError, match="home_path"):
        await sandbox._ensure_disks("ws", spec)
    with pytest.raises(SandboxSpecRejectedError, match="home_path"):
        await sandbox._create_compute(_row(), spec, (), None, no_claim_to_lose)
    assert list(local_root.iterdir()) == []


# -- the workspace disk ----------------------------------------------------------


async def test_the_workspace_disk_is_made_once_and_removed_with_its_sidecar(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    sidecar = local_root / ".tai-sandbox" / "ws.json"
    sandbox._make_workspace_disk("ws", session_spec(durability="persistent", labels={"team": "acme"}))
    (local_root / "ws" / "kept.txt").write_bytes(b"kept")
    written = json.loads(sidecar.read_text())
    assert (written["workspace_key"], written["image"], written["labels"]) == ("ws", "host", {"team": "acme"})

    sandbox._make_workspace_disk("ws", session_spec(durability="persistent", image="other"))
    assert (local_root / "ws" / "kept.txt").read_bytes() == b"kept"
    assert json.loads(sidecar.read_text()) == written

    await sandbox._remove_disks("ws")
    assert not (local_root / "ws").exists()
    assert not sidecar.exists()
    await sandbox._remove_disks("ws")


@pytest.mark.parametrize("stood", [False, True])
def test_a_sidecar_that_cannot_be_written_removes_the_disk_this_call_made_alone(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch, stood: bool
) -> None:
    if stood:
        (local_root / "ws").mkdir()

    def _half_written(self: Path, data: str, encoding: str | None = None) -> int:
        self.write_bytes(b"{")
        raise OSError("no space")

    monkeypatch.setattr(Path, "write_text", _half_written)
    with pytest.raises(SandboxError, match="not writable: no space") as raised:
        sandbox._make_workspace_disk("ws", session_spec(durability="persistent"))
    assert str(local_root) in str(raised.value)
    assert (local_root / "ws").exists() is stood
    assert not (local_root / ".tai-sandbox" / "ws.json").exists()


def test_a_root_no_directory_can_be_made_in_is_named(
    sandbox: LocalSandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_kit.settings import reset_all_settings

    occupied = tmp_path / "a-file"
    occupied.write_bytes(b"")
    monkeypatch.setenv("SANDBOX_LOCAL_ROOT", str(occupied))
    reset_all_settings()
    with pytest.raises(SandboxError, match="not writable") as raised:
        sandbox._make_workspace_disk("ws", session_spec(durability="persistent"))
    assert str(occupied) in str(raised.value)


# -- the compute -----------------------------------------------------------------


async def test_a_compute_is_listed_by_its_ref_with_the_row_it_serves(sandbox: LocalSandbox) -> None:
    ref = await _compute(sandbox)
    assert await sandbox._list_objects() == [
        ListedCompute(workspace_key="ws", durability="ephemeral", row_id="sbx-ws", provider_ref=ref)
    ]
    record = json.loads((compute_directory_of(ref) / "compute.json").read_text())
    assert record["markers"]["way_hosts"] == ["192.0.2.7"]
    assert await sandbox._destroy_compute(ref) is True


async def test_a_persistent_compute_comes_up_over_the_workspace_disk_or_not_at_all(
    sandbox: LocalSandbox, local_root: Path
) -> None:
    row = _row(durability="persistent")
    with pytest.raises(SandboxDiskGoneError) as gone:
        await _compute(sandbox, row)
    assert gone.value.disk == "workspace"
    assert list(local_root.iterdir()) == []

    sandbox._make_workspace_disk("ws", session_spec(durability="persistent"))
    ref = await _compute(sandbox, row)
    runtime = await _runtime(sandbox, ref)
    await runtime._put_file("/workspace/a.txt", b"a", existing_directory="/workspace")
    assert (local_root / "ws" / "a.txt").read_bytes() == b"a"
    await sandbox._destroy_compute(ref)
    assert (local_root / "ws").is_dir()


async def test_a_compute_whose_facts_cannot_be_written_is_removed(
    sandbox: LocalSandbox, local_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(directory: Path, facts: object) -> None:
        raise SandboxError("no space")

    monkeypatch.setattr(provider_module, "write_session_facts", _fail)
    with pytest.raises(SandboxError, match=r"^no space$"):
        await _compute(sandbox)
    assert list((local_root / ".tai-sandbox").iterdir()) == []


async def test_a_compute_left_on_the_key_is_removed_and_another_key_s_kept(sandbox: LocalSandbox) -> None:
    left = await _compute(sandbox)
    other = await _compute(sandbox, _row("ws-2"))
    ref = await _compute(sandbox)
    assert not compute_directory_of(left).exists()
    assert compute_directory_of(other).is_dir()
    assert compute_directory_of(ref).is_dir()


async def test_a_create_over_a_compute_left_on_the_key_renews_its_claim_before_removing_it(
    sandbox: LocalSandbox,
) -> None:
    left = await _compute(sandbox)
    standing_at_the_renewal: list[bool] = []

    async def _renew() -> None:
        standing_at_the_renewal.append(compute_directory_of(left).is_dir())

    ref = await _compute(sandbox, _row(), renew=_renew)
    assert standing_at_the_renewal == [True]
    assert not compute_directory_of(left).exists()
    assert compute_directory_of(ref).is_dir()


async def test_a_create_on_a_key_where_nothing_stands_makes_no_renewal(sandbox: LocalSandbox) -> None:
    async def _lost() -> None:
        raise ClaimLostError("the claim of the create was lost at its renewal")

    ref = await _compute(sandbox, renew=_lost)
    assert compute_directory_of(ref).is_dir()


@pytest.mark.parametrize(
    "stop",
    [
        ClaimLostError("the claim of the create was lost at its renewal"),
        SandboxError("the ledger did not answer"),
        asyncio.CancelledError(),
    ],
    ids=["claim-taken", "renewal-failed", "cancelled"],
)
async def test_a_creator_stopped_at_its_renewal_removes_nothing_of_the_compute_standing_on_its_key(
    sandbox: LocalSandbox, local_root: Path, stop: BaseException
) -> None:
    taker_s = await _compute(sandbox, _row())

    async def _renew() -> None:
        raise stop

    with pytest.raises(type(stop)) as stopped:
        await _compute(sandbox, _row(), renew=_renew)
    assert stopped.value is stop
    assert compute_directory_of(taker_s).is_dir()
    assert [path.name for path in (local_root / ".tai-sandbox").iterdir()] == [compute_directory_of(taker_s).name]


async def test_a_cleanup_that_fails_too_is_noted_on_the_failure_that_asked_for_it(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(*args: object, **kwargs: object) -> None:
        raise SandboxError("no space")

    def _stuck(*args: object) -> None:
        raise SandboxError("the host kept it")

    async def _stuck_compute(*args: object, **kwargs: object) -> bool:
        raise SandboxError("the host kept it")

    monkeypatch.setattr(provider_module, "write_session_facts", _fail)
    monkeypatch.setattr(provider_module, "remove_compute_directory", _stuck_compute)
    with pytest.raises(SandboxError, match="no space") as no_compute:
        await _compute(sandbox)
    monkeypatch.setattr(sandbox, "_write_sidecar", _fail)
    monkeypatch.setattr(sandbox, "_remove_tree", _stuck)
    with pytest.raises(SandboxError, match="no space") as no_disk:
        sandbox._make_workspace_disk("ws", session_spec(durability="persistent"))
    assert no_compute.value.__notes__ == no_disk.value.__notes__ == ["the host kept it"]


# -- the runtime session ---------------------------------------------------------


async def test_another_worker_s_session_of_a_compute_has_its_workspace_home_and_private_directory(
    sandbox: LocalSandbox,
) -> None:
    ref = await _compute(sandbox)
    mine, theirs = await _runtime(sandbox, ref), await _runtime(local_sandbox(), ref)
    await mine._put_file("/workspace/a.txt", b"a", existing_directory="/workspace")
    assert await theirs._get_file("/workspace/a.txt") == b"a"
    assert (theirs.workspace_path, theirs.home_path, theirs.private_dir_path) == ("/workspace", "/home/user", "/tmp")
    [written] = compute_directory_of(ref).glob("*/a.txt")
    assert written.read_bytes() == b"a"
    await sandbox._destroy_compute(ref)


async def test_a_command_is_spawned_with_the_provider_s_path_and_nothing_of_the_worker_s(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL", "top-secret")
    ref = await _compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    result = await runtime._exec(["env"], cwd=runtime.workspace_path, timeout_seconds=30, max_output_bytes=1000)
    assert result.stdout == "PATH=/usr/local/bin:/usr/bin:/bin\n"
    await sandbox._destroy_compute(ref)


async def test_a_command_under_the_kit_s_channels_gets_the_session_s_env_and_its_overlay(
    sandbox: LocalSandbox,
) -> None:
    ref = await _compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    env_file = base_env_path(runtime.private_dir_path)
    base = base_env_file({"BASE": SecretStr("base")}, home_path="/home/user")

    async def run(argv: list[str], stdin: bytes) -> ExecResult:
        return await runtime._exec(
            argv, cwd=runtime.workspace_path, stdin=stdin, timeout_seconds=30, max_output_bytes=1000
        )

    assert (await run(base_env_write_command(env_file), base)).exit_code == 0
    assert Path(env_file).stat().st_mode & 0o777 == 0o600
    block = env_block({"OVER": SecretStr("over")})
    command = wrap_exec(["sh", "-c", 'echo "$HOME $BASE $OVER"; cat'], env_file=env_file, block_length=len(block))
    assert (await run(command, block_stdin(block) + b"mine")).stdout == "/home/user base over\nmine"
    await sandbox._destroy_compute(ref)
    assert not Path(env_file).exists()


async def test_a_command_that_cannot_start_is_a_failure_and_the_session_serves_the_next(
    sandbox: LocalSandbox,
) -> None:
    ref = await _compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    cwd = runtime.workspace_path
    for start in (
        runtime._exec(["/nonexistent/binary"], cwd=cwd, timeout_seconds=30, max_output_bytes=1000),
        runtime._exec_start(["/nonexistent/binary"], cwd=cwd, timeout_seconds=30),
    ):
        with pytest.raises(SandboxError, match="could not spawn '/nonexistent/binary'"):
            await start
    result = await runtime._exec(["pwd"], cwd=cwd, timeout_seconds=30, max_output_bytes=1000)
    assert result.stdout == f"{cwd}\n"
    assert await runtime._stat(f"{cwd}/absent") is None
    await sandbox._destroy_compute(ref)


async def test_the_session_of_a_compute_that_is_gone_is_a_failure_naming_it(sandbox: LocalSandbox) -> None:
    ref = await _compute(sandbox)
    await sandbox._destroy_compute(ref)
    with pytest.raises(SandboxError, match=f"^the compute {compute_directory_of(ref)} is gone$"):
        await sandbox._session(ref, _row())


# -- the end of a compute's execs --------------------------------------------------


async def test_a_destroy_ends_every_exec_this_worker_started_through_any_session_of_the_compute(
    sandbox: LocalSandbox,
) -> None:
    ref = await _compute(sandbox)
    first, second = await _runtime(sandbox, ref), await _runtime(sandbox, ref)
    handle = await _start_sleep(first)
    one_shot = asyncio.create_task(
        second._exec(["sleep", "60"], cwd=second.workspace_path, timeout_seconds=60, max_output_bytes=1000)
    )
    await asyncio.sleep(0.2)

    assert await sandbox._destroy_compute(ref) is True

    await _assert_killed(handle)
    with pytest.raises(SandboxError, match=r"has ended$"):
        await one_shot
    with pytest.raises(SandboxError, match=r"has ended$"):
        await _start_sleep(first)
    assert await sandbox._destroy_compute(ref) is False


@pytest.mark.parametrize("door", ["listing", "destroy"])
async def test_a_compute_another_worker_removed_has_this_worker_s_execs_ended_at_its_next_act(
    sandbox: LocalSandbox, door: str
) -> None:
    ref = await _compute(sandbox)
    kept = await _compute(sandbox, _row("ws-2"))
    handle = await _start_sleep(await _runtime(sandbox, ref))
    running = await _start_sleep(await _runtime(sandbox, kept))
    shutil.rmtree(compute_directory_of(ref))

    if door == "listing":
        assert [obj.provider_ref for obj in await sandbox._list_objects() if isinstance(obj, ListedCompute)] == [kept]
    else:
        assert await sandbox._destroy_compute(ref) is False

    await _assert_killed(handle)
    assert running._process.running
    await sandbox._destroy_compute(kept)


async def test_a_cancelled_caller_of_a_one_shot_exec_gets_its_own_cancellation(sandbox: LocalSandbox) -> None:
    ref = await _compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    one_shot = asyncio.create_task(
        runtime._exec(["sleep", "60"], cwd=runtime.workspace_path, timeout_seconds=60, max_output_bytes=1000)
    )
    await asyncio.sleep(0.2)
    one_shot.cancel()
    with pytest.raises(asyncio.CancelledError):
        await one_shot
    await sandbox._destroy_compute(ref)


async def test_an_interactive_exec_the_end_overtook_as_it_started_is_killed_and_refused(
    sandbox: LocalSandbox,
) -> None:
    ref = await _compute(sandbox)
    started = await _start_sleep(await _runtime(sandbox, ref))
    execs = ComputeExecs("/computes/ws.0")

    async def _launch_as_it_ends() -> HostExecHandle:
        await execs.end()
        return started

    with pytest.raises(SandboxError, match=r"^the compute /computes/ws\.0 has ended$"):
        await execs.start(_launch_as_it_ends)
    await _assert_killed(started)
    await sandbox._destroy_compute(ref)


async def test_a_kill_that_fails_fails_the_destroy_with_the_others_made_and_is_tried_again(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = await _compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    stuck, other = await _start_sleep(runtime), await _start_sleep(runtime)

    async def _fail() -> None:
        raise SandboxError("the host refused the kill")

    with monkeypatch.context() as patched:
        patched.setattr(stuck, "kill", _fail)
        with pytest.raises(SandboxActsFailedError) as failed:
            await sandbox._destroy_compute(ref)
    assert [str(error) for error in failed.value.exceptions] == ["the host refused the kill"]
    await _assert_killed(other)
    assert compute_directory_of(ref).is_dir()

    assert await sandbox._destroy_compute(ref) is True
    await _assert_killed(stuck)


async def test_a_kill_that_fails_names_its_error_in_the_destroy_s_text(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = await _compute(sandbox)
    stuck = await _start_sleep(await _runtime(sandbox, ref))

    async def _fail() -> None:
        raise SandboxError("the host refused the kill")

    with monkeypatch.context() as patched:
        patched.setattr(stuck, "kill", _fail)
        with pytest.raises(SandboxActsFailedError) as failed:
            await sandbox._destroy_compute(ref)
    assert "failed: [SandboxError('the host refused the kill')]" in str(failed.value)

    assert await sandbox._destroy_compute(ref) is True
