"""The conformance checks against a provider whose execs are real host processes.

The in-memory fakes run nothing, so a check's effect on the processes it starts shows only
against execs that really run: each session here runs its execs in its own host directory.
"""

from __future__ import annotations

import dataclasses
import fcntl
import os
import signal
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar

import pytest
from tai42_contract.sandbox import ExecResult, SandboxExecHandle, SandboxStreamChunk, SandboxStreamExit

from tai42_kit.process_testing import process_has_ended
from tai42_kit.sandbox import (
    HostProcess,
    ManagedSandbox,
    ProviderRef,
    SandboxConformanceConfig,
    conformance_deadline,
    conformance_group_stop,
    conformance_output_holder,
)
from tai42_kit.sandbox.conformance_deadline import (
    check_exec_timeout_counts_output,
    check_interactive_timeout_counts_large_output,
    check_interactive_timeout_counts_output,
    check_kill_after_deadline,
    check_late_read_after_exit,
    check_late_read_of_large_output,
    check_output_closed_exec_killed_at_deadline,
    check_slow_read_of_large_output,
    check_unread_exec_killed_at_deadline,
)
from tai42_kit.sandbox.conformance_exec import check_exec_and_env
from tai42_kit.sandbox.conformance_group_stop import (
    check_interactive_deadline_kills_what_the_command_left_in_its_group,
    check_kill_kills_what_the_command_left_in_its_group,
    check_one_shot_deadline_kills_what_the_command_left_in_its_group,
)
from tai42_kit.sandbox.conformance_harness import overridden_settings, with_permissive_policy
from tai42_kit.sandbox.conformance_output_holder import (
    check_output_held_after_exit_read_to_end,
    check_output_holder_at_deadline_times_out,
    check_signalled_exec_with_output_holder_times_out,
)
from tai42_kit.time_testing import poll_until

from ..stream_drain import drain  # noqa: TID252 shared across the suite's packages
from .fakes import FAKE_CONFORMANCE_CONFIG, FakeSandbox, FakeSandboxSession, session_spec
from .host_exec_session import HostExecSession

_HOST_RUN_CONFIG = dataclasses.replace(FAKE_CONFORMANCE_CONFIG, image="host:run")


class _HostRunSession(HostExecSession):
    """Runs every exec in :attr:`workdir`; its teardown kills each one, as a host session's does."""

    workdir: ClassVar[Path]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.processes: list[HostProcess] = []

    @property
    def exec_dir(self) -> str:
        return str(self.workdir)

    async def _spawn(self, argv: Sequence[str], *, stdin: bool) -> HostProcess:
        process = await super()._spawn(argv, stdin=stdin)
        self.processes.append(process)
        return process


# How long the slow host takes to start each exec's command, the exec's deadline running.
_SLOW_HOST_START_SECONDS = 1.5


def _started_late(argv: Sequence[str]) -> list[str]:
    """``argv`` as a loaded host runs it: :data:`_SLOW_HOST_START_SECONDS` after its exec starts."""
    return ["sh", "-c", f'sleep {_SLOW_HOST_START_SECONDS}; exec "$@"', "sh", *argv]


class _SlowStartHostRunSession(_HostRunSession):
    """A loaded host: each exec's command, one-shot or interactive, starts late, its deadline running."""

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        return await super()._exec(
            _started_late(argv),
            cwd=cwd,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
        )

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        return await super()._exec_start(_started_late(argv), cwd=cwd, timeout_seconds=timeout_seconds)


# The smallest pipe: one its owner shrinks to a page (past a user's soft limit a host still gives two).
_LIMITED_PIPE_BYTES = 4096


class _LimitedPipeHostRunSession(_HostRunSession):
    """A host whose interactive execs' stdout pipes are the smallest: each one's owner shrinks it to one page.

    The command waits for a line on its stdin before it starts, so its pipe is sized before it writes.
    """

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        gated = ["sh", "-c", 'read -r _; exec "$@"', "sh", *argv]
        handle = await super()._exec_start(gated, cwd=cwd, timeout_seconds=timeout_seconds)
        process = self.processes[-1]
        stdout = process._transport.get_pipe_transport(1)
        assert stdout is not None
        fcntl.fcntl(stdout.get_extra_info("pipe").fileno(), fcntl.F_SETPIPE_SZ, _LIMITED_PIPE_BYTES)
        await process.write(b"\n")
        return handle


class _HostRunSandbox(FakeSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _HostRunSession

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        session = self.sessions[str(provider_ref["id"])]
        assert isinstance(session, _HostRunSession)
        for process in session.processes:
            await process.kill()
        return await super()._destroy_compute(provider_ref)


class _SlowStartHostRunSandbox(_HostRunSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _SlowStartHostRunSession


class _LimitedPipeHostRunSandbox(_HostRunSandbox):
    session_cls: ClassVar[type[FakeSandboxSession]] = _LimitedPipeHostRunSession


def _live_pids_in(workdir: Path) -> list[int]:
    """The pids of every live (non-zombie) host process whose cwd is ``workdir``."""
    pids: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if Path(os.readlink(entry / "cwd")) != workdir:
                continue
        except (FileNotFoundError, PermissionError):  # the process ended, or another user's
            continue
        if not process_has_ended(int(entry.name)):
            pids.append(int(entry.name))
    return pids


async def _until_none_live_in(workdir: Path) -> None:
    await poll_until(lambda: not _live_pids_in(workdir))


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The host directory every session of the test runs its execs in."""
    workdir = (tmp_path / "workspace").resolve()
    workdir.mkdir()
    monkeypatch.setattr(_HostRunSession, "workdir", workdir, raising=False)
    private_dir = tmp_path / "private"
    private_dir.mkdir()
    monkeypatch.setattr(_HostRunSession, "private_dir", private_dir, raising=False)
    return workdir


@pytest.fixture
def sandbox(workdir: Path) -> _HostRunSandbox:
    """A host-run provider over :func:`workdir`, its permissive policy bound."""
    return with_permissive_policy(_HostRunSandbox())


async def _passes_and_leaves_no_process(
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
    sandbox: _HostRunSandbox,
    workdir: Path,
) -> None:
    """``check`` passes against ``sandbox`` and every process it started in ``workdir`` is gone soon after."""
    try:
        await check(sandbox, _HOST_RUN_CONFIG)
        await _until_none_live_in(workdir)
    finally:
        for pid in _live_pids_in(workdir):
            os.kill(pid, signal.SIGKILL)


async def test_the_kill_after_deadline_check_stops_the_pipe_holder_it_starts(
    sandbox: _HostRunSandbox, workdir: Path
) -> None:
    await _passes_and_leaves_no_process(check_kill_after_deadline, sandbox, workdir)


async def test_a_host_exec_nothing_reads_passes_the_unread_exec_check(sandbox: _HostRunSandbox) -> None:
    await check_unread_exec_killed_at_deadline(sandbox, _HOST_RUN_CONFIG)


async def test_a_host_exec_timeout_passes_the_output_count_check(sandbox: _HostRunSandbox) -> None:
    await check_interactive_timeout_counts_output(sandbox, _HOST_RUN_CONFIG)


async def test_a_host_exec_that_closed_its_output_passes_the_closed_output_check(sandbox: _HostRunSandbox) -> None:
    await check_output_closed_exec_killed_at_deadline(sandbox, _HOST_RUN_CONFIG)


async def test_a_host_exec_ended_behind_its_unread_output_passes_the_large_output_late_read_check(
    sandbox: _HostRunSandbox,
) -> None:
    await check_late_read_of_large_output(sandbox, _HOST_RUN_CONFIG)


async def test_a_host_exec_ended_in_time_passes_the_large_output_slow_read_check(sandbox: _HostRunSandbox) -> None:
    await check_slow_read_of_large_output(sandbox, _HOST_RUN_CONFIG)


async def test_a_host_exec_timeout_passes_the_large_output_count_check(sandbox: _HostRunSandbox) -> None:
    await check_interactive_timeout_counts_large_output(sandbox, _HOST_RUN_CONFIG)


@pytest.mark.parametrize(
    "check", [check_output_holder_at_deadline_times_out, check_signalled_exec_with_output_holder_times_out]
)
async def test_a_host_exec_whose_output_a_process_holds_passes_the_output_holder_check_and_stops_its_writer(
    sandbox: _HostRunSandbox,
    workdir: Path,
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    await _passes_and_leaves_no_process(check, sandbox, workdir)


@pytest.mark.parametrize(
    "check",
    [
        check_one_shot_deadline_kills_what_the_command_left_in_its_group,
        check_interactive_deadline_kills_what_the_command_left_in_its_group,
        check_kill_kills_what_the_command_left_in_its_group,
    ],
)
async def test_a_host_exec_whose_command_left_a_process_in_its_group_passes_the_group_stop_check(
    sandbox: _HostRunSandbox,
    workdir: Path,
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    await _passes_and_leaves_no_process(check, sandbox, workdir)


# Every check whose verdict needs its exec to reach a point of its command (started, its output
# given, ended) before its deadline.
_HOST_PACED_CHECKS = [
    check_late_read_after_exit,
    check_late_read_of_large_output,
    check_slow_read_of_large_output,
    check_kill_after_deadline,
    check_exec_timeout_counts_output,
    check_interactive_timeout_counts_output,
    check_interactive_timeout_counts_large_output,
    check_unread_exec_killed_at_deadline,
    check_output_closed_exec_killed_at_deadline,
    check_output_held_after_exit_read_to_end,
    check_output_holder_at_deadline_times_out,
    check_signalled_exec_with_output_holder_times_out,
    check_one_shot_deadline_kills_what_the_command_left_in_its_group,
    check_interactive_deadline_kills_what_the_command_left_in_its_group,
    check_kill_kills_what_the_command_left_in_its_group,
]


@pytest.mark.parametrize("check", _HOST_PACED_CHECKS)
async def test_a_slow_host_passes_every_check_its_exec_must_reach_a_point_of_before_its_deadline(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]],
) -> None:
    # The late-read, read-to-end and group-stop kill cases' first deadlines brought within the slow host's delay.
    monkeypatch.setattr(conformance_deadline, "_LATE_READ_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(conformance_output_holder, "_HELD_TO_END_TIMEOUT_SECONDS", 4.0)
    monkeypatch.setattr(conformance_group_stop, "_LEFT_IN_GROUP_KILL_TIMEOUT_SECONDS", 1.0)
    await _passes_and_leaves_no_process(check, with_permissive_policy(_SlowStartHostRunSandbox()), workdir)


@pytest.mark.parametrize(
    "check",
    [check_late_read_of_large_output, check_slow_read_of_large_output, check_interactive_timeout_counts_large_output],
)
async def test_a_host_whose_pipes_hold_one_page_passes_the_large_output_checks(
    workdir: Path, check: Callable[[ManagedSandbox, SandboxConformanceConfig], Awaitable[None]]
) -> None:
    await _passes_and_leaves_no_process(check, with_permissive_policy(_LimitedPipeHostRunSandbox()), workdir)


async def test_a_host_exec_passes_the_exec_and_env_check(sandbox: _HostRunSandbox) -> None:
    await check_exec_and_env(sandbox, _HOST_RUN_CONFIG)


async def test_a_host_exec_with_no_deadline_answers_its_input_past_the_output_bound_and_ends_with_it(
    sandbox: _HostRunSandbox,
) -> None:
    session = await sandbox.create_session(session_spec(workspace_key="no-deadline"))
    with overridden_settings(sandbox, exec_output_max_bytes=4):
        handle = await session.exec_start(["cat"], timeout_seconds=None)
        for line in (b"the first line\n", b"the second line\n"):
            await handle.write_stdin(line)
            assert await anext(handle.output) == SandboxStreamChunk(stream="stdout", data=line)
        await handle.close_stdin()
        assert await drain(handle.output) == [SandboxStreamExit(exit_code=0)]
    await session.destroy()
