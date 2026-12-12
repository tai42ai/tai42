"""The host process: its pipes, its spawn, and a kill that reaches its whole group."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import errno
import logging
import os
import resource
import select
import signal
import socket
import subprocess
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from tai42_contract.sandbox import (
    SandboxError,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.process_testing import kill_process, process_is_gone
from tai42_kit.sandbox import HostProcess, anchored_exec, host_process, run_host_process
from tai42_kit.sandbox.host_process import _OUTPUT_HIGH_WATER, _PipeProtocol
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until_blocking, poll_until, poll_until_blocking

from ...fifo_release import release_the_reader  # noqa: TID252 shared across the suite's packages
from ...stream_drain import drain  # noqa: TID252 shared across the suite's packages
from .children import (
    GROUP_SURVIVOR,
    HOLD_ENDED,
    PENDING_WRITE_FAILED,
    PIPE_HOLDER,
    SPAWNED,
    STDIN_CLOSED,
    STDIN_CUT,
    STDIN_HOLDER,
    WAITS_TO_WRITE_OUTPUT,
    drain_process,
    exec_handle,
    exited,
    first_pid,
    group_becomes,
    group_members,
    holding_descendant,
    kernel_wait,
    open_the_loops_own_fds,
    recorded_killpg,
    spawn,
)

# An exec output bound no case reaches.
OUTPUT_UNBOUNDED = 1 << 40


async def test_output_chunks_are_tallied_and_end_after_the_exit() -> None:
    process = await spawn("sh", "-c", "printf out; printf errs >&2; exit 3")
    chunks = await drain_process(process)
    assert b"".join(c.data for c in chunks if c.stream == "stdout") == b"out"
    assert b"".join(c.data for c in chunks if c.stream == "stderr") == b"errs"
    assert (process.stdout_len, process.stderr_len) == (3, 4)
    assert process.exit_code() == 3


async def test_a_child_whose_output_nobody_reads_blocks_until_it_is_read() -> None:
    size = 10_000_000  # far past the output buffer and the pipe buffers
    process = await spawn("sh", "-c", f"head -c {size} /dev/zero; head -c {size} /dev/zero >&2")
    try:
        # Nobody reads, so past the high-water mark the buffer stops taking the child's output and
        # the child blocks on its pipe. The loop delivers every read it already took off the pipe
        # when reading pauses (uvloop takes several in one batch), so what was taken is bounded by
        # the pipe, not by the mark, and it stays the same while the child waits.
        await poll_until(lambda: process.stdout_len > _OUTPUT_HIGH_WATER)
        taken = process.stdout_len + process.stderr_len
        pgid = process._transport.get_pid()
        # The loop runs throughout the wait: had it taken more, the child would not stay blocked.
        await poll_until(lambda: any(kernel_wait(pid) in WAITS_TO_WRITE_OUTPUT for pid in group_members(pgid)))
        assert process.stdout_len + process.stderr_len == taken < size
        assert process.returncode is None
        chunks = await drain_process(process)
    finally:
        await process.kill()
    assert sum(len(c.data) for c in chunks if c.stream == "stdout") == size
    assert sum(len(c.data) for c in chunks if c.stream == "stderr") == size
    assert process.exit_code() == 0


async def test_written_stdin_reaches_the_child_until_it_is_closed() -> None:
    process = await spawn("cat", stdin=True)
    await process.write(b"hello")
    process.close_stdin()
    chunks = await drain_process(process)
    assert b"".join(c.data for c in chunks) == b"hello"
    assert process.exit_code() == 0
    with pytest.raises(SandboxError, match="stdin is closed or the exec has exited"):
        await process.write(b"late")


async def test_a_child_spawned_without_stdin_reads_eof_not_the_host_stdin() -> None:
    read_end, write_end = os.pipe()
    os.write(write_end, b"HOST-PROCESS-STDIN")
    os.close(write_end)
    saved_stdin = os.dup(0)
    os.dup2(read_end, 0)
    try:
        process = await spawn("cat")
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
        os.close(read_end)
    chunks = await drain_process(process)
    assert b"".join(c.data for c in chunks) == b""
    assert process.exit_code() == 0


async def test_a_write_into_a_pipe_the_child_closed_raises() -> None:
    # The child closes its stdin and keeps running, so the write meets a broken pipe.
    process = await spawn("sh", "-c", "exec 0<&-; echo closed; sleep 30", stdin=True)
    try:
        assert await process.next_output() == SandboxStreamChunk(stream="stdout", data=b"closed\n")
        with pytest.raises(SandboxError, match="stdin"):
            await process.write(b"x" * 1_000_000)
    finally:
        await process.kill()


async def test_a_write_larger_than_the_pipe_waits_for_the_child_to_read_it() -> None:
    data = b"x" * 4_000_000  # far past the pipe buffer, so the write pauses until the child reads
    process = await spawn("sh", "-c", "wc -c", stdin=True)
    await process.write(data)
    process.close_stdin()
    chunks = await drain_process(process)
    assert int(b"".join(c.data for c in chunks)) == len(data)


async def test_a_write_the_child_stops_reading_mid_way_raises(tmp_path: Path) -> None:
    # The write fills the pipe and waits; the child then closes its stdin, so the wait ends in the loss.
    release = tmp_path / "release"
    os.mkfifo(release)
    process = await spawn("sh", "-c", 'cat "$1" >/dev/null; exec 0<&-; exec sleep 30', "sh", str(release), stdin=True)
    try:
        writing = asyncio.ensure_future(process.write(b"x" * 4_000_000))
        # One loop pass runs the write up to its wait on the full pipe.
        await asyncio.sleep(0)
        assert not writing.done()
        await release_the_reader(release)
        with pytest.raises(
            SandboxError, match=r"^sandbox exec stdin write failed: the exec's stdin pipe is closed$"
        ) as raised:
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                await writing
        assert isinstance(raised.value.__cause__, BrokenPipeError)
    finally:
        await process.kill()


class _ExitedChild(asyncio.SubprocessTransport):
    """A child that exited with code 0, its stdin the given pipe transport and no other pipe."""

    def __init__(self, stdin: asyncio.WriteTransport) -> None:
        super().__init__()
        self._stdin = stdin

    def get_pipe_transport(self, fd: int) -> asyncio.BaseTransport | None:
        return self._stdin if fd == 0 else None

    def get_returncode(self) -> int | None:
        return 0

    def close(self) -> None:
        pass


@pytest.mark.parametrize("reader_left", [True, False], ids=["a-reader-left", "no-reader-left"])
async def test_an_exit_with_stdin_unwritten_is_a_cut_only_while_a_reader_is_left(reader_left: bool) -> None:
    # The exit is handled before the write side learns the pipe lost its reader, an order the
    # event loop may take when both arrive together: only a reader left makes the dropped bytes a cut.
    read_end, write_end = os.pipe()
    stdin, _ = await asyncio.get_running_loop().connect_write_pipe(asyncio.BaseProtocol, os.fdopen(write_end, "wb"))
    try:
        stdin.write(b"x" * 1_000_000)  # past the pipe buffer, so most of it stays unwritten
        if not reader_left:
            os.close(read_end)
        protocol = _PipeProtocol(asyncio.get_running_loop())
        protocol.connection_made(_ExitedChild(stdin))
        protocol.process_exited()
        protocol.pipe_connection_lost(1, None)
        protocol.pipe_connection_lost(2, None)
        if reader_left:
            with pytest.raises(SandboxError, match=STDIN_CUT):
                await protocol.take()
        else:
            assert await protocol.take() is None
    finally:
        if not stdin.is_closing():
            stdin.abort()
        if reader_left:
            os.close(read_end)


# Past the output buffer's high-water mark by less than the least a pipe holds (POSIX: ``PIPE_BUF``),
# so once the buffer stops reading, what it left fits in the pipe and the child writes all of it
# while nobody reads, whatever the pipe's capacity on a loaded host.
_PAST_THE_BUFFER = _OUTPUT_HIGH_WATER + select.PIPE_BUF - 1


async def test_a_child_is_running_until_it_exits_with_no_process_left_holding_its_output() -> None:
    process = await spawn("sh", "-c", f"read line; exec head -c {_PAST_THE_BUFFER} /dev/zero", stdin=True)
    assert process.running
    process.close_stdin()
    await exited(process)
    # Output the child wrote is still unread: the child is over all the same.
    assert not process.running
    chunks = await drain_process(process)
    assert sum(len(chunk.data) for chunk in chunks) == _PAST_THE_BUFFER


async def test_a_child_whose_descendant_holds_its_output_is_running_after_its_exit() -> None:
    async with holding_descendant(PIPE_HOLDER) as (process, _holder_pid):
        process.close_stdin()
        await exited(process)
        assert process.running


async def test_a_child_that_closed_its_output_is_running_until_it_exits() -> None:
    process = await spawn("sh", "-c", "exec >/dev/null 2>&1; exec sleep 30")
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while process._protocol._open_outputs:
            await asyncio.sleep(0.01)
    assert process.running
    await process.kill()
    assert not process.running


async def test_a_kill_counts_the_output_the_child_left_unread_in_its_pipes(tmp_path: Path) -> None:
    # Once the buffer stops reading, the child writes a little more to each pipe: those bytes stay
    # unread in the pipes until the kill closes them.
    written = tmp_path / "written"
    process = await spawn(
        "sh",
        "-c",
        f"head -c {_PAST_THE_BUFFER} /dev/zero; read line; printf ab; printf cde >&2; touch {written}; exec sleep 30",
        stdin=True,
    )
    await poll_until(lambda: process._protocol._reading_paused)
    await process.write(b"go\n")
    await poll_until(written.exists)
    await process.kill()
    assert (process.stdout_len, process.stderr_len) == (_PAST_THE_BUFFER + 2, 3)


async def test_kill_ends_the_output_at_once_while_a_descendant_holds_the_pipes() -> None:
    async with holding_descendant(PIPE_HOLDER) as (process, _holder_pid):
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await process.kill()
            assert await process.next_output() is None
        assert process.exit_code() == -signal.SIGKILL
        await process.kill()  # idempotent once the child has exited
        assert process.exit_code() == -signal.SIGKILL


async def test_a_kill_after_the_child_exited_ends_the_output_while_a_descendant_holds_the_pipes() -> None:
    async with holding_descendant(PIPE_HOLDER) as (process, _holder_pid):
        process.close_stdin()
        await exited(process)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await process.kill()
            assert await process.next_output() is None
        assert process.exit_code() == 0


async def test_a_kill_cancelled_while_it_waits_for_the_exit_still_ends_the_output() -> None:
    async with holding_descendant(PIPE_HOLDER) as (process, _holder_pid):
        killing = asyncio.ensure_future(process.kill())
        await asyncio.sleep(0)
        # A cancel at every loop pass while the kill waits for the child's exit.
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not killing.done():
                killing.cancel()
                await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await killing
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            assert await process.next_output() is None
        assert process.exit_code() == -signal.SIGKILL


@pytest.mark.parametrize("stdin_closed_first", [False, True], ids=["stdin-open", "stdin-closing"])
async def test_a_kill_fails_a_write_pending_on_a_stdin_a_descendant_holds_and_every_later_one(
    stdin_closed_first: bool,
) -> None:
    async with holding_descendant(STDIN_HOLDER) as (process, _holder_pid):
        # More than the pipe holds, which nobody reads: the write stays pending.
        writing = asyncio.ensure_future(process.write(b"x" * 1_000_000))
        await asyncio.sleep(0.2)
        assert not writing.done()
        if stdin_closed_first:
            # A close waits for the pipe to take what is buffered.
            process.close_stdin()
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await process.kill()
            with pytest.raises(SandboxError, match=PENDING_WRITE_FAILED):
                await writing
            assert await process.next_output() is None
        with pytest.raises(SandboxError, match=STDIN_CLOSED):
            await process.write(b"later")


async def test_kill_after_the_child_exited_stops_what_it_left_running_in_its_group() -> None:
    process = await spawn(*GROUP_SURVIVOR)
    survivor_pid = await first_pid(process)
    try:
        await exited(process)
        await process.kill()
        assert await process_is_gone(survivor_pid), "the kill left the child's group member running"
    finally:
        kill_process(survivor_pid)


async def test_a_kill_after_the_anchor_was_killed_from_outside_sends_nothing_to_the_group_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    process = await spawn(*GROUP_SURVIVOR)
    pid = process._transport.get_pid()
    survivor_pid = await first_pid(process)
    try:
        await exited(process)
        for other in group_members(pid) - {survivor_pid}:
            kill_process(other)
        assert await group_becomes(pid, {survivor_pid})
        with recorded_killpg(monkeypatch) as calls, caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox"):
            await process.kill()
        assert calls == []
        assert HOLD_ENDED.format(pid=pid) in caplog.messages
    finally:
        kill_process(survivor_pid)


async def test_a_kill_after_the_group_emptied_never_signals_a_process_that_reused_the_pgid() -> None:
    process = await spawn("true")
    handle = exec_handle(process, timeout_seconds=WAIT_TIMEOUT_S)
    assert await drain(handle.output) == [SandboxStreamExit(exit_code=0)]
    pid = process._transport.get_pid()
    for other in group_members(pid):
        kill_process(other)
    assert await group_becomes(pid, set())
    # The group is empty, so its id is free: the next process started with that pid, as its
    # own group leader, is no part of the exec.
    try:
        with open("/proc/sys/kernel/ns_last_pid", "w") as next_pid:
            next_pid.write(str(pid - 1))
    except (PermissionError, FileNotFoundError):
        pytest.skip("writing /proc/sys/kernel/ns_last_pid needs CAP_CHECKPOINT_RESTORE over the pid namespace")
    unrelated = subprocess.Popen(["sleep", "100"], start_new_session=True)
    try:
        assert unrelated.pid == pid, "another process took the freed pid first"
        await handle.kill()
        await asyncio.sleep(0.3)
        assert unrelated.poll() is None, "the kill signalled a process that reused the exec's pgid"
    finally:
        unrelated.kill()
        unrelated.wait(WAIT_TIMEOUT_S)


async def test_a_second_kill_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    process = await spawn("sleep", "30")
    with recorded_killpg(monkeypatch) as calls:
        await process.kill()
        await process.kill()
    assert calls == [process._transport.get_pid()]


async def test_a_kill_still_reaches_what_survived_the_commands_own_group_signal() -> None:
    process = await spawn(
        "sh", "-c", 'trap "" TERM; sh -c "trap \\"\\" TERM; exec sleep 120" & echo "$!"; kill -TERM 0'
    )
    survivor_pid = await first_pid(process)
    try:
        await exited(process)
        assert process.exit_code() == 0
        await process.kill()
        assert await process_is_gone(survivor_pid), "the kill left the command's TERM-proof survivor running"
    finally:
        kill_process(survivor_pid)


async def test_no_process_keeps_the_exec_group_after_a_kill_or_a_completed_run() -> None:
    killed = await spawn(*GROUP_SURVIVOR)
    survivor_pid = await first_pid(killed)
    try:
        await exited(killed)
        await killed.kill()
        assert await group_becomes(killed._transport.get_pid(), set())
    finally:
        kill_process(survivor_pid)
    completed = await spawn("true")
    await run_host_process(completed, stdin=None, timeout_seconds=WAIT_TIMEOUT_S, output_max_bytes=OUTPUT_UNBOUNDED)
    assert await group_becomes(completed._transport.get_pid(), set())


async def test_a_spawn_with_no_program_raises_before_anything_starts() -> None:
    with pytest.raises(ValueError, match="argv"):
        await HostProcess.spawn([], cwd=os.getcwd(), env={"PATH": os.environ["PATH"]}, stdin=False)


async def test_a_kill_after_the_anchor_ended_still_kills_the_running_command_alone(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    process = await spawn("sleep", "30")
    pid = process._transport.get_pid()
    [anchor] = group_members(pid) - {pid}
    kill_process(anchor)
    assert await process_is_gone(anchor)
    with recorded_killpg(monkeypatch) as calls, caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox"):
        await asyncio.wait_for(process.kill(), timeout=WAIT_TIMEOUT_S)
    assert process.returncode == -signal.SIGKILL
    assert calls == []
    assert HOLD_ENDED.format(pid=pid) in caplog.messages


# Prepended to the bootstrap, a stall before it does anything, so its spawn waits on the report.
_BOOTSTRAP_STALLS = "import time\ntime.sleep(60)\n"


def _bootstrap_pids(marker: str) -> list[int]:
    """The pids of the processes whose argv holds ``marker``."""
    found = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True, check=False)
    return [int(pid) for pid in found.stdout.split()]


def _bootstrap_waits_for_its_env(marker: str) -> bool:
    """Whether the bootstrap whose argv holds ``marker`` is blocked reading its env pipe."""
    return any(kernel_wait(pid) == "pipe_read" for pid in _bootstrap_pids(marker))


async def _until_the_bootstrap(marker: str, *, running: bool, deadline: float, failure: str) -> None:
    """Wait until a bootstrap whose argv holds ``marker`` runs, or no longer runs; fail at ``deadline``."""
    loop = asyncio.get_running_loop()
    wanted = 0 if running else 1
    while subprocess.run(["pgrep", "-f", marker], capture_output=True, check=False).returncode != wanted:
        assert loop.time() < deadline, failure
        await asyncio.sleep(0.05)


async def test_a_spawn_cancelled_while_it_waits_for_the_bootstrap_stops_it_and_closes_its_fds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await open_the_loops_own_fds()
    monkeypatch.setattr(anchored_exec, "ANCHORED_EXEC", _BOOTSTRAP_STALLS + anchored_exec.ANCHORED_EXEC)
    marker = str(tmp_path / "command-ran")
    open_fds = set(os.listdir("/dev/fd"))
    spawning = asyncio.ensure_future(spawn("touch", marker))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_TIMEOUT_S
    await _until_the_bootstrap(marker, running=True, deadline=deadline, failure="the bootstrap never started")
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await spawning
    await _until_the_bootstrap(
        marker,
        running=False,
        deadline=deadline + WAIT_TIMEOUT_S,
        failure="the cancelled spawn left its bootstrap running",
    )
    assert set(os.listdir("/dev/fd")) == open_fds, "the cancelled spawn left an fd of its own open"


async def test_a_spawn_cancelled_as_its_bootstrap_starts_stops_it_and_closes_its_fds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await open_the_loops_own_fds()
    monkeypatch.setattr(anchored_exec, "ANCHORED_EXEC", _BOOTSTRAP_STALLS + anchored_exec.ANCHORED_EXEC)
    started = HostProcess.__init__

    def started_then_cancelled(
        process: HostProcess, transport: asyncio.SubprocessTransport, protocol: _PipeProtocol, hold: socket.socket
    ) -> None:
        started(process, transport, protocol, hold)
        spawning = asyncio.current_task()
        assert spawning is not None
        # The cancel lands at the spawn's first await once its bootstrap runs.
        spawning.cancel()

    monkeypatch.setattr(HostProcess, "__init__", started_then_cancelled)
    marker = str(tmp_path / "command-ran")
    open_fds = set(os.listdir("/dev/fd"))
    spawning = asyncio.ensure_future(spawn("touch", marker))
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await spawning
    await _until_the_bootstrap(
        marker,
        running=False,
        deadline=asyncio.get_running_loop().time() + WAIT_TIMEOUT_S,
        failure="the cancelled spawn left its bootstrap running",
    )
    assert set(os.listdir("/dev/fd")) == open_fds, "the cancelled spawn left an fd of its own open"


async def test_a_spawn_cancelled_again_while_it_cleans_up_still_stops_its_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(anchored_exec, "ANCHORED_EXEC", _BOOTSTRAP_STALLS + anchored_exec.ANCHORED_EXEC)
    marker = str(tmp_path / "command-ran")
    # More env than a pipe holds, so its write is still pending at the cancels.
    env = {"PATH": os.environ["PATH"], "ACME_LARGE": "x" * 100_000, "ACME_OTHER": "y" * 100_000}
    loop = asyncio.get_running_loop()
    try:
        spawning = asyncio.ensure_future(HostProcess.spawn(["touch", marker], cwd=os.getcwd(), env=env, stdin=False))
        deadline = loop.time() + WAIT_TIMEOUT_S
        await _until_the_bootstrap(marker, running=True, deadline=deadline, failure="the bootstrap never started")
        # A cancel, then another at every loop pass while the spawn cleans up.
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not spawning.done():
                spawning.cancel()
                await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await spawning
        await _until_the_bootstrap(
            marker,
            running=False,
            deadline=deadline + WAIT_TIMEOUT_S,
            failure="the twice-cancelled spawn left its bootstrap running",
        )
    finally:
        subprocess.run(["pkill", "-KILL", "-f", marker], check=False)


async def test_a_spawn_cancelled_while_its_bootstrap_waits_for_its_env_signals_the_group_before_the_env_pipe_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A feed that stops after its second write and leaves its end open: the bootstrap waits for the rest of its env.
    writes = 0
    feed_write = anchored_exec.PipeFeed._write

    def write_twice_then_wait(feed: anchored_exec.PipeFeed) -> None:
        nonlocal writes
        writes += 1
        feed_write(feed)
        if not feed._stopped and writes >= 2:
            feed._loop.remove_writer(feed._fd)

    monkeypatch.setattr(anchored_exec.PipeFeed, "_write", write_twice_then_wait)
    # The kit's thread preempted between the cancel's landing and the hold check.
    kill_group = HostProcess.kill_group

    def kill_group_after_a_stall(process: HostProcess) -> bool:
        time.sleep(0.2)
        return kill_group(process)

    monkeypatch.setattr(HostProcess, "kill_group", kill_group_after_a_stall)
    # The cancel lands in the spawn's wait for the report, never in the loop's own start of the child.
    waits_for_the_report = asyncio.Event()
    read_report = host_process.read_to_eof

    async def read_report_noted(fd: int) -> bytes:
        waits_for_the_report.set()
        return await read_report(fd)

    monkeypatch.setattr(host_process, "read_to_eof", read_report_noted)
    marker = str(tmp_path / "command-ran")
    # More env than a pipe holds, so the bootstrap's read of it is still pending at the cancel.
    env = {"PATH": os.environ["PATH"], "ACME_LARGE": "x" * 200_000}
    spawning = asyncio.ensure_future(HostProcess.spawn(["touch", marker], cwd=os.getcwd(), env=env, stdin=False))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_TIMEOUT_S
    await _until_the_bootstrap(marker, running=True, deadline=deadline, failure="the bootstrap never started")
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await waits_for_the_report.wait()
    [pid] = map(int, subprocess.run(["pgrep", "-f", marker], capture_output=True, check=False).stdout.split())
    with recorded_killpg(monkeypatch) as calls, caplog.at_level(logging.WARNING, logger="tai42_kit.sandbox"):
        spawning.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                await spawning
    assert calls == [pid], "the cancelled spawn did not signal its bootstrap's group"
    assert HOLD_ENDED.format(pid=pid) not in caplog.messages
    await _until_the_bootstrap(
        marker,
        running=False,
        deadline=deadline + WAIT_TIMEOUT_S,
        failure="the cancelled spawn left its bootstrap running",
    )


async def test_a_spawn_cancelled_in_the_loops_own_start_of_its_child_never_runs_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await open_the_loops_own_fds()
    held: list[HostProcess] = []
    started = HostProcess.__init__

    def started_noted(
        process: HostProcess, transport: asyncio.SubprocessTransport, protocol: _PipeProtocol, hold: socket.socket
    ) -> None:
        started(process, transport, protocol, hold)
        held.append(process)

    monkeypatch.setattr(HostProcess, "__init__", started_noted)
    marker = str(tmp_path / "command-ran")
    open_fds = set(os.listdir("/dev/fd"))
    # An env a pipe holds whole: only the kit's order keeps the bootstrap from taking it at once.
    spawning = asyncio.ensure_future(spawn("touch", marker))
    # One step of the spawn: its child is forked and it waits in the loop's own start of the child.
    await asyncio.sleep(0)
    # The kit's thread held until the bootstrap waits for its env, which only the loop writes.
    poll_until_blocking(lambda: _bootstrap_waits_for_its_env(marker))
    spawning.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await spawning
    assert not held, "the cancel did not land in the loop's own start of the child"
    assert not Path(marker).exists(), "the cancelled spawn ran the command"
    await _until_the_bootstrap(
        marker,
        running=False,
        deadline=asyncio.get_running_loop().time() + WAIT_TIMEOUT_S,
        failure="the cancelled spawn left its bootstrap running",
    )
    assert set(os.listdir("/dev/fd")) == open_fds, "the cancelled spawn left an fd of its own open"


def _open_fds() -> set[int]:
    """The fds this process has open, each probed: a listing of them holds one of its own."""
    open_fds: set[int] = set()
    for fd in range(max(int(name) for name in os.listdir("/proc/self/fd")) + 1):
        try:
            os.fstat(fd)
        except OSError:
            continue
        open_fds.add(fd)
    return open_fds


@pytest.mark.parametrize(
    "free_fds",
    [
        pytest.param(2, id="room-for-the-hold-socket-pair"),
        pytest.param(4, id="room-for-the-report-pipe-too"),
    ],
)
async def test_a_spawn_out_of_fds_closes_every_fd_it_made(free_fds: int) -> None:
    open_fds = _open_fds()
    # The fd limit that leaves exactly ``free_fds`` numbers free below it.
    limit = next(n for n in range(len(open_fds) + free_fds + 1) if n - len(open_fds & set(range(n))) == free_fds)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    try:
        with pytest.raises(OSError, match="Too many open files") as raised:
            await HostProcess.spawn(["true"], cwd=os.getcwd(), env={}, stdin=False)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert raised.value.errno == errno.EMFILE
    assert _open_fds() == open_fds, "the spawn left an fd it made open"


@contextlib.asynccontextmanager
async def _default_executor_busy() -> AsyncIterator[None]:
    """The running loop's default executor, one worker, held busy for the block."""
    loop = asyncio.get_running_loop()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    release = threading.Event()
    busy = loop.run_in_executor(None, park_until_blocking, release)
    try:
        yield
    finally:
        release.set()
        await busy


async def test_a_spawn_does_not_wait_on_a_busy_default_executor() -> None:
    async with _default_executor_busy():
        process = await asyncio.wait_for(
            HostProcess.spawn(["true"], cwd=os.getcwd(), env={"PATH": os.environ["PATH"]}, stdin=False),
            timeout=WAIT_TIMEOUT_S,
        )
        SPAWNED.append(process)
        result = await run_host_process(
            process, stdin=None, timeout_seconds=WAIT_TIMEOUT_S, output_max_bytes=OUTPUT_UNBOUNDED
        )
    assert result.exit_code == 0


# Prepended to the bootstrap, a stall before it reads its env, with a child of its own that leaves
# the exec's group and keeps every fd of the bootstrap open, the env pipe's read end among them,
# after the kill.
_BOOTSTRAP_STALLS_WITH_A_CHILD = """\
import os, time
if os.fork() == 0:
    os.setsid()
    time.sleep(60)
    os._exit(0)
time.sleep(60)
"""


async def test_a_spawn_cancelled_before_its_env_was_written_closes_its_fds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await open_the_loops_own_fds()
    monkeypatch.setattr(anchored_exec, "ANCHORED_EXEC", _BOOTSTRAP_STALLS_WITH_A_CHILD + anchored_exec.ANCHORED_EXEC)
    marker = str(tmp_path / "command-ran")
    # More env than a pipe holds, so its write is still pending at the cancel.
    env = {"PATH": os.environ["PATH"], "ACME_LARGE": "x" * 100_000, "ACME_OTHER": "y" * 100_000}
    try:
        async with _default_executor_busy():
            open_fds = set(os.listdir("/dev/fd"))
            spawning = asyncio.ensure_future(
                HostProcess.spawn(["touch", marker], cwd=os.getcwd(), env=env, stdin=False)
            )
            # The bootstrap and its child.
            await poll_until(lambda: len(_bootstrap_pids(marker)) >= 2)
            spawning.cancel()
            with pytest.raises(asyncio.CancelledError):
                async with asyncio.timeout(WAIT_TIMEOUT_S):
                    await spawning
            assert set(os.listdir("/dev/fd")) == open_fds, "the cancelled spawn left an fd of its own open"
    finally:
        subprocess.run(["pkill", "-KILL", "-f", marker], check=False)
