"""A session's environment: its file in every compute its create makes, and each exec under it with its overlay."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxError,
    SandboxExecHandle,
    SandboxRefusedError,
    SandboxSession,
    SandboxSpecRejectedError,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, KitSandboxSession, run_host_process
from tai42_kit.sandbox.conformance_harness import with_permissive_policy
from tai42_kit.sandbox.exec_channels import base_env_write_command, block_stdin, env_block
from tai42_kit.sandbox.ledger import CreateOutcome
from tai42_kit.time_testing import in_virtual_time, wait_reached

from .fakes import FakeExecHandle, FakeSandbox, FakeSandboxSession, permissive_sandbox_of, session_spec
from .session_ways import KEY, arrange, persistent_spec, row_of

_ENV_FILE = "/private/tai-env"
_SECRET = "a-secret-value"
_OVERLAY = {"TOKEN": SecretStr(_SECRET)}


def _runtime(sandbox: FakeSandbox, key: str = KEY) -> FakeSandboxSession:
    [compute] = sandbox.objects_of(key)
    return sandbox.sessions[str(compute.provider_ref["id"])]


# -- the file a create writes -------------------------------------------------------------------


@pytest.mark.parametrize("way", [CreateOutcome.FIRST, CreateOutcome.ADOPTION, CreateOutcome.WAKE])
async def test_every_create_writes_its_spec_s_env_into_its_compute(way: CreateOutcome) -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    await arrange(sandbox, way)
    session = await sandbox.create_session(persistent_spec(env={"WHICH": SecretStr("this create's")}))
    assert _runtime(sandbox).private_files == {
        _ENV_FILE: b"export HOME='/home/user'\nexport WHICH='this create'\\''s'\n",
    }
    assert (await session.exec(["printenv", "WHICH"], timeout_seconds=5)).stdout == "this create's\n"


class _DeclaredHomeSession(FakeSandboxSession):
    """A session whose home an exec finds at a path of its own, not the spec's."""

    @property
    def home_path(self) -> str:
        return "/declared/home"


async def test_the_file_s_home_is_where_the_session_declares_an_exec_finds_it() -> None:
    sandbox = permissive_sandbox_of(_DeclaredHomeSession)
    session = await sandbox.create_session(session_spec(workspace_key=KEY))
    assert _runtime(sandbox).private_files == {_ENV_FILE: b"export HOME='/declared/home'\n"}
    assert (await session.exec(["printenv", "HOME"], timeout_seconds=5)).stdout == "/declared/home\n"


async def test_a_create_s_env_reaches_no_primitive_and_no_command_line() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    session = await sandbox.create_session(session_spec(workspace_key=KEY, env=_OVERLAY))
    await session.exec(["true"], env={"OTHER": SecretStr("another-secret")}, timeout_seconds=5)
    assert [spec.env for spec in sandbox.created_specs] == [{}]
    commands = "\n".join(_runtime(sandbox).command_lines)
    assert _SECRET not in commands
    assert "another-secret" not in commands


async def test_an_env_its_file_cannot_carry_refuses_the_create_before_anything_is_written() -> None:
    sandbox = with_permissive_policy(FakeSandbox())
    with pytest.raises(SandboxSpecRejectedError, match=r"^env name NOT-A-NAME is not a shell variable name$"):
        await sandbox.create_session(persistent_spec(env={"NOT-A-NAME": SecretStr(_SECRET)}))
    assert sandbox.acts == []
    assert await row_of(sandbox) is None


class _NoSpaceSession(FakeSandboxSession):
    """A session whose private directory takes no file."""

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        if list(argv) == base_env_write_command(_ENV_FILE):
            return ExecResult(exit_code=1, stdout="", stderr="no space left\n")
        return await super()._exec(
            argv, cwd=cwd, stdin=stdin, timeout_seconds=timeout_seconds, max_output_bytes=max_output_bytes
        )


async def test_an_env_file_that_cannot_be_written_fails_the_create_and_ends_its_compute() -> None:
    sandbox = permissive_sandbox_of(_NoSpaceSession)
    with pytest.raises(
        SandboxError,
        match=r"^the write of the environment of sandbox session sbx-.* failed with exit code 1: no space left$",
    ) as failed:
        await sandbox.create_session(session_spec(workspace_key=KEY, env=_OVERLAY))
    assert type(failed.value) is SandboxError
    assert _SECRET not in str(failed.value)
    assert sandbox.objects_of(KEY) == []


# -- an exec's overlay --------------------------------------------------------------------------


async def _session_of(session_cls: type[FakeSandboxSession]) -> tuple[FakeSandbox, KitSandboxSession]:
    sandbox = permissive_sandbox_of(session_cls)
    return sandbox, await sandbox.create_session(session_spec(workspace_key=KEY, env={"BASE": SecretStr("base")}))


async def test_an_overlay_goes_over_the_session_s_env_for_its_exec_alone() -> None:
    _, session = await _session_of(FakeSandboxSession)
    overlaid = await session.exec(["printenv", "BASE"], env={"BASE": SecretStr("over")}, timeout_seconds=5)
    assert overlaid.stdout == "over\n"
    assert (await session.exec(["printenv", "BASE"], timeout_seconds=5)).stdout == "base\n"
    assert (await session.exec(["printenv", "HOME"], timeout_seconds=5)).stdout == "/home/user\n"


@pytest.mark.parametrize("env", [None, {}, _OVERLAY], ids=["no-env", "an-empty-env", "an-overlay"])
async def test_a_command_reads_its_own_stdin_alone(env: dict[str, SecretStr] | None) -> None:
    sandbox, session = await _session_of(FakeSandboxSession)
    assert (await session.exec(["cat"], env=env, stdin=b"mine", timeout_seconds=5)).stdout == "mine"
    assert (await session.exec(["cat"], env=env, timeout_seconds=5)).stdout == ""
    handle = await session.exec_start(["cat"], env=env, timeout_seconds=5)
    await handle.write_stdin(b"mine")
    await handle.close_stdin()
    items = [item async for item in handle.output]
    assert items == [SandboxStreamChunk(stream="stdout", data=b"mine"), SandboxStreamExit(exit_code=0)]
    [started] = _runtime(sandbox).handles
    assert started.block == env_block(env or {})


_EXECS: list[Callable[[SandboxSession, list[str], dict[str, SecretStr] | None], Awaitable[object]]] = [
    lambda session, argv, env: session.exec(argv, env=env, timeout_seconds=5),
    lambda session, argv, env: session.exec_start(argv, env=env, timeout_seconds=5),
]


@pytest.mark.parametrize("run", _EXECS, ids=["exec", "exec_start"])
@pytest.mark.parametrize(
    ("argv", "env", "refusal"),
    [
        ([], None, "the exec names no command"),
        (["true"], {"NOT-A-NAME": SecretStr(_SECRET)}, "env name NOT-A-NAME is not a shell variable name"),
        (["true"], {"NUL": SecretStr("a\0b")}, "the value of env name NUL is not UTF-8 text free of NUL bytes"),
    ],
    ids=["no-command", "a-name-no-shell-takes", "a-nul-byte"],
)
async def test_an_exec_its_wrapper_cannot_carry_is_refused_before_it_starts(
    run: Callable[..., Awaitable[object]], argv: list[str], env: dict[str, SecretStr] | None, refusal: str
) -> None:
    sandbox, session = await _session_of(FakeSandboxSession)
    sandbox.acts.clear()
    with pytest.raises(SandboxRefusedError) as refused:
        await run(session, argv, env)
    assert str(refused.value) == refusal
    assert sandbox.acts == []


# -- an interactive exec its overlay does not reach ---------------------------------------------


class _BlockRefusingHandle(FakeExecHandle):
    """A handle whose first write fails, or hangs, and whose kill may fail, as its test sets."""

    failure: ClassVar[Exception | None]
    kill_failure: ClassVar[Exception | None]
    writing: ClassVar[asyncio.Event]
    killed: ClassVar[list[str]]

    async def write_stdin(self, data: bytes) -> None:
        self.writing.set()
        if self.failure is not None:
            raise self.failure
        await asyncio.Event().wait()

    async def kill(self) -> None:
        await asyncio.sleep(0.01)
        self.killed.append("killed")
        if self.kill_failure is not None:
            raise self.kill_failure
        await super().kill()


class _BlockRefusingSession(FakeSandboxSession):
    handle_cls: ClassVar[type[FakeExecHandle]] = _BlockRefusingHandle


@pytest.fixture
def refusing(monkeypatch: pytest.MonkeyPatch) -> type[_BlockRefusingHandle]:
    monkeypatch.setattr(_BlockRefusingHandle, "failure", None, raising=False)
    monkeypatch.setattr(_BlockRefusingHandle, "kill_failure", None, raising=False)
    monkeypatch.setattr(_BlockRefusingHandle, "writing", asyncio.Event(), raising=False)
    monkeypatch.setattr(_BlockRefusingHandle, "killed", [], raising=False)
    return _BlockRefusingHandle


async def test_an_interactive_exec_its_overlay_does_not_reach_is_killed_and_fails(
    refusing: type[_BlockRefusingHandle],
) -> None:
    _, session = await _session_of(_BlockRefusingSession)
    refusing.failure = SandboxError("the stream is closed")
    with pytest.raises(SandboxError) as failed:
        await session.exec_start(["cat"], env=_OVERLAY, timeout_seconds=5)
    assert failed.value is refusing.failure
    assert refusing.killed == ["killed"]


async def test_a_kill_that_fails_after_the_overlay_s_failure_is_noted_on_it(
    refusing: type[_BlockRefusingHandle],
) -> None:
    _, session = await _session_of(_BlockRefusingSession)
    refusing.failure = SandboxError("the stream is closed")
    refusing.kill_failure = SandboxError("the engine does not answer")
    with pytest.raises(SandboxError) as failed:
        await session.exec_start(["cat"], env=_OVERLAY, timeout_seconds=5)
    assert failed.value is refusing.failure
    assert failed.value.__notes__ == [
        "the kill of the sandbox exec its environment did not reach failed: SandboxError('the engine does not answer')"
    ]


@in_virtual_time
async def test_a_start_cancelled_while_its_overlay_is_written_kills_its_exec(
    refusing: type[_BlockRefusingHandle],
) -> None:
    _, session = await _session_of(_BlockRefusingSession)
    start = asyncio.create_task(session.exec_start(["cat"], env=_OVERLAY, timeout_seconds=5))
    await wait_reached(refusing.writing, "the overlay's write")
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start
    assert refusing.killed == ["killed"]


# -- under a real shell -------------------------------------------------------------------------


class _HostSession(FakeSandboxSession):
    """A session whose execs run on this host, its private directory there too."""

    private_dir: ClassVar[Path]

    @property
    def private_dir_path(self) -> str:
        return str(self.private_dir)

    async def _spawn(self, argv: Sequence[str], *, stdin: bool) -> HostProcess:
        return await HostProcess.spawn(argv, cwd=self.private_dir_path, env={"PATH": os.environ["PATH"]}, stdin=stdin)

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        process = await self._spawn(argv, stdin=stdin is not None)
        return await run_host_process(
            process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=max_output_bytes
        )

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float) -> SandboxExecHandle:
        deadline = ExecDeadline.from_now(timeout_seconds)
        return HostExecHandle(await self._spawn(argv, stdin=True), deadline=deadline)


async def test_a_real_command_runs_under_the_session_s_env_and_its_overlay_on_either_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_HostSession, "private_dir", tmp_path, raising=False)
    _, session = await _session_of(_HostSession)
    argv = ["sh", "-c", 'echo "$HOME $BASE $TOKEN"; cat']
    expected = f"/home/user base {_SECRET}\nmine"
    assert (await session.exec(argv, env=_OVERLAY, stdin=b"mine", timeout_seconds=5)).stdout == expected

    handle = await session.exec_start(argv, env=_OVERLAY, timeout_seconds=5)
    try:
        await handle.write_stdin(b"mine")
        await handle.close_stdin()
        items = [item async for item in handle.output]
    finally:
        await handle.kill()
    assert b"".join(item.data for item in items if isinstance(item, SandboxStreamChunk)).decode() == expected
    assert items[-1] == SandboxStreamExit(exit_code=0)


def test_an_empty_block_puts_nothing_on_the_command_s_stdin() -> None:
    assert block_stdin(env_block({})) == b""
