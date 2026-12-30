"""The execs a worker starts in a compute, run through the runtime session's entry, and their end with the compute,
on the stand-in tools of :mod:`fake_host`."""

from __future__ import annotations

import asyncio
import shutil
import signal

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxActsFailedError,
    SandboxError,
    SandboxStreamChunk,
    SandboxStreamExit,
)
from tai42_kit.sandbox import HostExecHandle, ListedCompute, ProviderRef, compute_directory_of
from tai42_kit.sandbox.exec_channels import (
    base_env_file,
    base_env_path,
    base_env_write_command,
    block_stdin,
    env_block,
    wrap_exec,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from tai42_sandbox_local.computes import end_compute
from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.provider import LocalSandbox
from tai42_sandbox_local.sessions import LocalSandboxSession

from .conftest import create_compute, session_row


async def _runtime(sandbox: LocalSandbox, ref: ProviderRef) -> LocalSandboxSession:
    runtime = await sandbox._session(ref, session_row())
    assert isinstance(runtime, LocalSandboxSession)
    return runtime


async def _start_sleep(runtime: LocalSandboxSession) -> HostExecHandle:
    handle = await runtime._exec_start(["sleep", "60"], cwd=runtime.workspace_path, timeout_seconds=60)
    assert isinstance(handle, HostExecHandle)
    return handle


async def _start_running_sleep(runtime: LocalSandboxSession, ref: ProviderRef) -> HostExecHandle:
    """A ``sleep`` started, returned once it runs in the session's workspace."""
    argv = ["sh", "-c", "touch .running && exec sleep 60"]
    handle = await runtime._exec_start(argv, cwd=runtime.workspace_path, timeout_seconds=60)
    assert isinstance(handle, HostExecHandle)
    running = compute_directory_of(ref) / "scratch" / "workspace" / ".running"
    await poll_until(running.exists)
    return handle


async def _assert_killed(handle: HostExecHandle) -> None:
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        items = [item async for item in handle.output]
    assert items == [SandboxStreamExit(exit_code=-signal.SIGKILL)]


# -- a command in the session ------------------------------------------------------


async def test_a_command_is_spawned_with_the_provider_s_path_and_nothing_of_the_worker_s(
    sandbox: LocalSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL", "top-secret")
    ref = await create_compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    result = await runtime._exec(["env"], cwd=runtime.workspace_path, timeout_seconds=30, max_output_bytes=1000)
    assert result.stdout == "PATH=/usr/local/bin:/usr/bin:/bin\n"
    await sandbox._destroy_compute(ref)


async def test_a_command_under_the_kit_s_channels_gets_the_session_s_env_and_its_overlay(
    sandbox: LocalSandbox,
) -> None:
    ref = await create_compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    env_file = base_env_path(runtime.private_dir_path)
    base = base_env_file({"BASE": SecretStr("base")}, home_path="/home/user")

    async def run(argv: list[str], stdin: bytes) -> ExecResult:
        return await runtime._exec(
            argv, cwd=runtime.workspace_path, stdin=stdin, timeout_seconds=30, max_output_bytes=1000
        )

    assert (await run(base_env_write_command(env_file), base)).exit_code == 0
    assert (await run(["stat", "-c", "%a", env_file], b"")).stdout == "600\n"
    block = env_block({"OVER": SecretStr("over")})
    command = wrap_exec(["sh", "-c", 'echo "$HOME $BASE $OVER"; cat'], env_file=env_file, block_length=len(block))
    assert (await run(command, block_stdin(block) + b"mine")).stdout == "/home/user base over\nmine"
    await sandbox._destroy_compute(ref)


async def test_an_exec_in_a_compute_whose_holder_is_gone_is_a_failure_naming_it(sandbox: LocalSandbox) -> None:
    ref = await create_compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    await end_compute(ref)
    with pytest.raises(SandboxError, match=f"^the namespace holder of session {session_row().id} is gone$"):
        await runtime._exec(["true"], cwd=runtime.workspace_path, timeout_seconds=30, max_output_bytes=1000)


async def test_an_interactive_exec_with_no_deadline_runs_until_the_compute_ends(sandbox: LocalSandbox) -> None:
    ref = await create_compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    handle = await runtime._exec_start(["cat"], cwd=runtime.workspace_path, timeout_seconds=None)
    output = aiter(handle.output)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await handle.write_stdin(b"first")
        assert await anext(output) == SandboxStreamChunk(stream="stdout", data=b"first")
        await handle.write_stdin(b"second")
        assert await anext(output) == SandboxStreamChunk(stream="stdout", data=b"second")
        await sandbox._destroy_compute(ref)
        assert [item async for item in output] == [SandboxStreamExit(exit_code=-signal.SIGKILL)]


# -- the end of a compute's execs --------------------------------------------------


async def test_a_destroy_ends_every_exec_this_worker_started_through_any_session_of_the_compute(
    sandbox: LocalSandbox,
) -> None:
    ref = await create_compute(sandbox)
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
    ref = await create_compute(sandbox)
    kept = await create_compute(sandbox, session_row("ws-2"))
    handle = await _start_running_sleep(await _runtime(sandbox, ref), ref)
    running = await _start_sleep(await _runtime(sandbox, kept))
    shutil.rmtree(compute_directory_of(ref))

    if door == "listing":
        assert [obj.provider_ref for obj in await sandbox._list_objects() if isinstance(obj, ListedCompute)] == [kept]
    else:
        assert await sandbox._destroy_compute(ref) is False

    await _assert_killed(handle)
    assert running._process.running
    await end_compute(ref)
    await sandbox._destroy_compute(kept)


async def test_a_cancelled_caller_of_a_one_shot_exec_gets_its_own_cancellation(sandbox: LocalSandbox) -> None:
    ref = await create_compute(sandbox)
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
    ref = await create_compute(sandbox)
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
    ref = await create_compute(sandbox)
    runtime = await _runtime(sandbox, ref)
    stuck, other = await _start_sleep(runtime), await _start_sleep(runtime)

    async def _fail() -> None:
        raise SandboxError("the host refused the kill")

    with monkeypatch.context() as patched:
        patched.setattr(stuck, "kill", _fail)
        with pytest.raises(SandboxActsFailedError) as failed:
            await sandbox._destroy_compute(ref)
    assert [str(error) for error in failed.value.exceptions] == ["the host refused the kill"]
    assert "failed: [SandboxError('the host refused the kill')]" in str(failed.value)
    await _assert_killed(other)
    assert compute_directory_of(ref).is_dir()

    assert await sandbox._destroy_compute(ref) is True
    await _assert_killed(stuck)
