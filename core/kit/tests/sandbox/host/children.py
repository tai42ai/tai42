"""Spawning host children in tests, and watching what they leave in their process group."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest
from tai42_contract.sandbox import SandboxStreamChunk

from tai42_kit.process_testing import kill_process
from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, run_host_process
from tai42_kit.sandbox.exec_deadline import DeadlineVerdict
from tai42_kit.time_testing import WAIT_TIMEOUT_S, condition_holds_within_bound

# Every holder below sleeps past ``WAIT_TIMEOUT_S``: a kill that waited on its pipes fails the test's wait.

# A child that leaves a descendant in its own session holding the child's stdout and stderr (the
# shell gives a background job ``/dev/null`` for its stdin), then echoes stdin until EOF. The
# descendant prints its pid once it is in its own session.
PIPE_HOLDER = ("sh", "-c", "setsid sh -c 'echo \"$$\"; exec sleep 120' & exec cat")

# An exec output bound no case reaches.
OUTPUT_UNBOUNDED = 1 << 40


# A child that leaves a descendant in its own session holding the child's stdin as well, never
# reading it, then sleeps. The descendant prints its pid once it is in its own session.
STDIN_HOLDER = ("sh", "-c", "exec 3<&0; setsid sh -c 'echo \"$$\"; exec sleep 120' 0<&3 & exec sleep 120")


# The same, with the descendant's output sent to /dev/null once it printed its pid, and a child
# that exits half a second in, so its output ends at its exit while the descendant holds stdin.
EXITING_STDIN_HOLDER = (
    "sh",
    "-c",
    "exec 3<&0; setsid sh -c 'echo \"$$\"; exec sleep 120 >/dev/null 2>&1' 0<&3 & exec sleep 0.5",
)


# A child that leaves a descendant in its own process group holding its stdout, prints the
# descendant's pid, and exits.
GROUP_SURVIVOR = ("sh", "-c", 'sleep 120 & echo "$!"')


# The same, with the descendant's output sent to /dev/null, so the child's output ends at its exit.
DETACHED_SURVIVOR = ("sh", "-c", 'sleep 120 >/dev/null 2>&1 & echo "$!"')


# The warning a kill logs when the group's anchor was gone before it.
HOLD_ENDED = (
    "sandbox exec group hold for pid {pid} ended before the kill: processes the command left running "
    "in its group may still run"
)


# Every process a test spawned, killed when the test ends so none outlives it with its group held.
SPAWNED: list[HostProcess] = []


async def spawn(*argv: str, stdin: bool = False) -> HostProcess:
    process = await HostProcess.spawn(argv, cwd=os.getcwd(), env={"PATH": os.environ["PATH"]}, stdin=stdin)
    SPAWNED.append(process)
    return process


def exec_handle(process: HostProcess, *, timeout_seconds: float) -> HostExecHandle:
    """The interactive handle over the started ``process``, its ``timeout_seconds`` deadline fixed now."""
    return HostExecHandle(process, deadline=ExecDeadline.from_now(timeout_seconds))


async def deadline_stop_ran(handle: HostExecHandle) -> DeadlineVerdict:
    """Wait for ``handle``'s deadline to start its stop, and for that stop to end; its verdict."""
    stop = handle._deadline_stop
    await asyncio.wait_for(stop.started.wait(), WAIT_TIMEOUT_S)
    assert stop.task is not None
    return await asyncio.wait_for(asyncio.shield(stop.task), WAIT_TIMEOUT_S)


async def open_the_loops_own_fds() -> None:
    """Run one child to its end, so the fds the loop opens at its first spawn and keeps are open.

    uvloop opens ``/dev/null`` at its first spawn and holds it for the loop's life; an fd
    snapshot taken after this call holds it, so it never counts as an fd a later spawn left open.
    """
    process = await HostProcess.spawn(["true"], cwd=os.getcwd(), env={"PATH": os.environ["PATH"]}, stdin=False)
    await run_host_process(process, stdin=None, timeout_seconds=WAIT_TIMEOUT_S, output_max_bytes=OUTPUT_UNBOUNDED)


def group_members(pgid: int) -> set[int]:
    """The pids of every process whose process-group id is ``pgid``."""
    found = subprocess.run(["pgrep", "-g", str(pgid)], capture_output=True, text=True, check=False)
    if found.returncode not in (0, 1):
        raise AssertionError(f"pgrep failed: {found.stderr}")
    return {int(pid) for pid in found.stdout.split()}


# Where a process sleeps writing to an output nobody drains: a full pipe, or a full socket (uvloop's
# child output). Linux 6.15 renamed an anonymous pipe's ``pipe_write`` to ``anon_pipe_write``; a
# writer that splices into the pipe (uutils' ``head``) sleeps in ``pipe_wait_writable``.
WAITS_TO_WRITE_OUTPUT = frozenset({"pipe_write", "anon_pipe_write", "pipe_wait_writable", "sock_alloc_send_pskb"})

# Where a process sleeps reading an empty pipe; ``anon_pipe_read`` from Linux 6.15 on.
WAITS_TO_READ_A_PIPE = frozenset({"pipe_read", "anon_pipe_read"})


def running_program(pid: int) -> str:
    """The program process ``pid`` runs now, as its first argument names it; empty once it is gone."""
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode()
    except (FileNotFoundError, ProcessLookupError):
        return ""


def kernel_wait(pid: int) -> str:
    """The kernel function process ``pid`` sleeps in, as ``/proc/<pid>/wchan`` names it; empty once it is gone."""
    try:
        return Path(f"/proc/{pid}/wchan").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return ""


async def group_becomes(pgid: int, members: set[int]) -> bool:
    """Whether the group ``pgid`` holds exactly ``members`` within ``WAIT_TIMEOUT_S``."""
    return await condition_holds_within_bound(lambda: group_members(pgid) == members)


@contextlib.contextmanager
def recorded_signals(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, int]]]:
    """Record each ``os.killpg`` and ``os.kill`` that sends a signal, as its name and id, while still sending it.

    Signal 0 sends none.
    """
    calls: list[tuple[str, int]] = []

    def recording(name: str, real: Callable[[int, int], None]) -> Callable[[int, int], None]:
        def send(target: int, sig: int) -> None:
            if sig != 0:
                calls.append((name, target))
            real(target, sig)

        return send

    monkeypatch.setattr(os, "killpg", recording("killpg", os.killpg))
    monkeypatch.setattr(os, "kill", recording("kill", os.kill))
    yield calls


async def drain_process(process: HostProcess) -> list[SandboxStreamChunk]:
    chunks: list[SandboxStreamChunk] = []
    while (chunk := await process.next_output()) is not None:
        chunks.append(chunk)
    return chunks


async def first_pid(process: HostProcess) -> int:
    first = await process.next_output()
    assert first is not None
    return int(first.data.split()[0])


async def exited(process: HostProcess) -> None:
    """Wait for the child's exit; raises ``TimeoutError`` past ``WAIT_TIMEOUT_S``."""
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while process.returncode is None:
            await asyncio.sleep(0.01)


# What a write into the child's stdin raises once its exit closed it: a write pending at the exit,
# and a write made after it.
PENDING_WRITE_FAILED = r"^sandbox exec stdin write failed: the exec's stdin pipe is closed$"
STDIN_CLOSED = r"^sandbox exec stdin is closed or the exec has exited; cannot write$"


# What a run, and an interactive exec's output, raise once the command exited with input still
# unwritten while a process it started held its stdin.
STDIN_CUT = (
    r"^sandbox exec stdin was cut: the exec exited with code 0 while a process it started still held "
    r"its stdin, with [1-9][0-9]* bytes of its input unwritten$"
)


@contextlib.asynccontextmanager
async def holding_descendant(argv: tuple[str, ...]) -> AsyncIterator[tuple[HostProcess, int]]:
    """A started child whose descendant prints its pid first, and that pid; the descendant is killed by pid on exit."""
    process = await spawn(*argv, stdin=True)
    descendant_pid = await first_pid(process)
    try:
        yield process, descendant_pid
    finally:
        kill_process(descendant_pid)
        await process.kill()
