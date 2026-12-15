"""The output-holder checks of the sandbox conformance suite: an exec whose output a process it started holds.

A process an exec's command started, outside its process group, can hold the exec's output
past the command's exit: the exec runs while it does. A one-shot exec is read to that output's
end, and an exec still held at its deadline times out, however it is read, its command exited
or running on.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

from tai42_contract.sandbox import (
    SandboxExecHandle,
    SandboxExecTimeoutError,
    SandboxSession,
    SandboxStreamExit,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_growing_deadline import (
    DeadlineCaseUnjudgedError,
    judge_at_growing_deadlines,
    remove_leftovers_and_read_clock,
)
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    has_file,
    output_bound_out_of_reach,
    stop_descendant,
)
from tai42_kit.sandbox.exec_kill import OUTPUT_HELD_NOTE

# The first ``timeout_seconds`` of the output-holder cases' execs.
_HELD_OUTPUT_TIMEOUT_SECONDS = 1.0

# How long past its deadline an output-holder case gives the provider to raise the exec's
# timeout, and how long it gives ``kill()`` to return after it: the writer outlives both.
_HELD_OUTPUT_END_SECONDS = 10.0
_HELD_OUTPUT_KILL_SECONDS = 10.0

# The file, in the session's working directory, where the output-holder cases' writer records
# its pid.
_OUTPUT_WRITER_PIDFILE = ".tai42-conformance-output-writer"

# How long the output-holder cases' paused reader waits after each chunk.
_OUTPUT_HOLDER_READ_PAUSE_SECONDS = 0.2

# The writer the output-holder cases' execs start: a process that leaves the exec's process
# group (``setsid``), keeps its stdout and writes to it without pause for ever, its pid
# recorded.
_OUTPUT_WRITER = f"setsid sh -c 'echo \"$$\" > {_OUTPUT_WRITER_PIDFILE}; exec cat /dev/zero' &"

# The output-holder cases' execs: one whose command exits at once after it starts the writer,
# and one whose command runs on past its deadline.
_OUTPUT_HELD_AFTER_EXIT_ARGV = ("sh", "-c", f"{_OUTPUT_WRITER} exit 0")
_OUTPUT_HELD_WHILE_RUNNING_ARGV = ("sh", "-c", f"{_OUTPUT_WRITER} exec sleep 60")

# The exec that stops an output-holder case's writer once its run is done. A writer already gone
# is stopped too: once its exec's stream is cut, a write to the output nothing reads may end it.
# A missing pidfile, or a writer still there that the kill cannot signal, fails the stop.
_STOP_OUTPUT_WRITER_ARGV = (
    "sh",
    "-c",
    f'p=$(cat {_OUTPUT_WRITER_PIDFILE}) || exit 1; kill -KILL "$p" 2>/dev/null || ! test -e "/proc/$p"',
)

# The read-to-end case's exec: its command exits at once with a status of its own, leaving a
# writer outside its process group (``setsid``) that holds its stdout and writes a line a second,
# long enough to outlive any bound a provider puts on the stream of an exec whose process has
# exited; its timeout is far longer than the writer's life.
_HELD_TO_END_LINES = 4
_HELD_TO_END_EXIT_CODE = 3
_HELD_TO_END_ARGV = (
    "sh",
    "-c",
    f'setsid sh -c \'i=1; while :; do echo "$i"; [ "$i" = {_HELD_TO_END_LINES} ] && exit 0; '
    f"i=$((i + 1)); sleep 1; done' & exit {_HELD_TO_END_EXIT_CODE}",
)
_HELD_TO_END_TIMEOUT_SECONDS = 30.0
# How long the read-to-end case's writer holds the exec's output: its first line to its last.
_HELD_TO_END_SECONDS = _HELD_TO_END_LINES - 1


# How each output-holder case reads its exec: ``(pause_seconds, first_read_past_deadline, how)``.
_OUTPUT_HOLDER_READS = (
    (0.0, False, "read as it came"),
    (_OUTPUT_HOLDER_READ_PAUSE_SECONDS, False, "read with pauses"),
    (0.0, True, "first read past its deadline"),
)


async def check_output_held_after_exit_read_to_end(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An ``exec`` whose output a process it started holds past the command's exit is read to that output's end.

    The exec's command exits at once with a status of its own, while a writer it started outside
    its group writes a line every second for several seconds: the exec runs while the writer
    holds its output, so the call returns the command's exit code and every line, in order, once
    the writer has ended, well within its timeout.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:
        lines = "".join(f"{i}\n" for i in range(1, _HELD_TO_END_LINES + 1))

        async def _case(deadline_seconds: float) -> None:
            started = time.monotonic()
            try:
                result = await session.exec(list(_HELD_TO_END_ARGV), timeout_seconds=deadline_seconds)
            except SandboxExecTimeoutError as exc:
                if exc.stdout_len < len(lines):
                    raise DeadlineCaseUnjudgedError("its writer had not written every line by its deadline") from exc
                raise AssertionError(
                    "an exec whose output a process it started held past the command's exit timed out"
                    " after that process wrote every line"
                ) from exc
            took = time.monotonic() - started
            if (result.exit_code, result.stdout) != (_HELD_TO_END_EXIT_CODE, lines):
                raise AssertionError(
                    "an exec whose output a process it started held past the command's exit returned"
                    f" exit {result.exit_code} and stdout {result.stdout!r}, not exit {_HELD_TO_END_EXIT_CODE}"
                    f" and {lines!r}"
                )
            if took < _HELD_TO_END_SECONDS:
                raise AssertionError(
                    f"an exec whose output a process it started held for {_HELD_TO_END_SECONDS}s"
                    f" returned in {took:.2f}s"
                )

        await judge_at_growing_deadlines(_case, _HELD_TO_END_TIMEOUT_SECONDS, "the read-to-end case")
    finally:
        await session.destroy()


async def check_output_holder_at_deadline_times_out(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An exec whose output a process it started still holds at its deadline times out, however it is read.

    The exec's command starts a writer that leaves its process group, keeps the exec's stdout
    and writes to it without pause for ever, then exits at once. While a process the command
    started holds its output the exec is still running: at its deadline it times out, whether
    its output is read as it comes, read more slowly than the writer writes, or first read past
    the deadline.
    """
    await _assert_held_output_times_out(sandbox, config, _OUTPUT_HELD_AFTER_EXIT_ARGV, "whose command had exited")


async def check_signalled_exec_with_output_holder_times_out(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An exec running at its deadline, its output held by a process outside its group, times out however it is read.

    As :func:`check_output_holder_at_deadline_times_out`, but the command runs on past its
    deadline after it starts the writer: the deadline's kill stops the command, never the
    writer, and the exec times out all the same.
    """
    await _assert_held_output_times_out(
        sandbox, config, _OUTPUT_HELD_WHILE_RUNNING_ARGV, "whose command ran on past it"
    )


async def _assert_held_output_times_out(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig, argv: Sequence[str], what: str
) -> None:
    """Run the output-holder exec ``argv`` once per read of :data:`_OUTPUT_HOLDER_READS` and assert each times out.

    Each run's output raises :class:`SandboxExecTimeoutError` within
    :data:`_HELD_OUTPUT_END_SECONDS` of the deadline, counting no fewer stdout bytes than the
    reader received and noted :data:`~tai42_kit.sandbox.exec_kill.OUTPUT_HELD_NOTE`; then
    ``kill()`` returns, and the run stops its writer through a one-shot exec. ``what`` names the
    exec in the failures. A run whose exec gave no stdout, read or counted, is unjudged: its writer,
    which writes only once outside the exec's group, had not by the deadline's kill.
    """
    with output_bound_out_of_reach(sandbox):
        session = await sandbox.create_session(conformance_spec(config))
        try:
            for pause_seconds, first_read_past_deadline, how in _OUTPUT_HOLDER_READS:
                failure = f"an exec {what}, its output still held by a process it started, {how},"

                async def _case(
                    deadline_seconds: float,
                    pause_seconds: float = pause_seconds,
                    past: bool = first_read_past_deadline,
                    failure: str = failure,
                ) -> None:
                    await _run_held_output(session, argv, deadline_seconds, pause_seconds, past, failure)

                await judge_at_growing_deadlines(_case, _HELD_OUTPUT_TIMEOUT_SECONDS, f"the output-holder case {how}")
        finally:
            await session.destroy()


async def _run_held_output(
    session: SandboxSession,
    argv: Sequence[str],
    deadline_seconds: float,
    pause_seconds: float,
    first_read_past_deadline: bool,
    failure: str,
) -> None:
    """One run of the output-holder exec ``argv`` at ``deadline_seconds``, read as the other arguments say."""
    started = await remove_leftovers_and_read_clock(session, _OUTPUT_WRITER_PIDFILE)
    handle = await session.exec_start(list(argv), timeout_seconds=deadline_seconds)
    judged = False
    try:
        if first_read_past_deadline:
            await asyncio.sleep(deadline_seconds * 1.5)
        timeout, received = await _held_timeout_of(handle, started + deadline_seconds, pause_seconds, failure)
        if not (timeout.stdout_len or received):
            await handle.kill()
            raise DeadlineCaseUnjudgedError("its writer gave no output before its deadline")
        judged = True
        if timeout.stdout_len < received:
            raise AssertionError(
                f"{failure} timed out counting {timeout.stdout_len} stdout bytes of the {received} it gave"
            ) from timeout
        if OUTPUT_HELD_NOTE not in getattr(timeout, "__notes__", ()):
            raise AssertionError(
                f"{failure} timed out without noting that a process still held its output"
            ) from timeout
        try:
            async with asyncio.timeout(_HELD_OUTPUT_KILL_SECONDS):
                await handle.kill()
        except TimeoutError as exc:
            raise AssertionError(
                f"{failure} did not return from kill() within {_HELD_OUTPUT_KILL_SECONDS}s of its timeout"
            ) from exc
    finally:
        if judged or await has_file(session, _OUTPUT_WRITER_PIDFILE):
            await stop_descendant(session, _STOP_OUTPUT_WRITER_ARGV, "output-holder")


async def _held_timeout_of(
    handle: SandboxExecHandle, deadline: float, pause_seconds: float, failure: str
) -> tuple[SandboxExecTimeoutError, int]:
    """The timeout ``handle``'s output raises and the stdout bytes received before it.

    The reader pauses ``pause_seconds`` after each chunk. Output that ends instead, with an exit
    item or none, or raises no timeout within :data:`_HELD_OUTPUT_END_SECONDS` of the exec's
    ``deadline`` (a time of the running loop's clock), fails the check.
    """
    received = 0
    ended: SandboxStreamExit | None = None
    try:
        async with asyncio.timeout_at(deadline + _HELD_OUTPUT_END_SECONDS):
            async for item in handle.output:
                if isinstance(item, SandboxStreamExit):
                    ended = item
                    break
                if item.stream == "stdout":
                    received += len(item.data)
                if pause_seconds:
                    await asyncio.sleep(pause_seconds)
    except SandboxExecTimeoutError as exc:
        return exc, received
    except TimeoutError as exc:
        raise AssertionError(
            f"{failure} did not raise its timeout within {_HELD_OUTPUT_END_SECONDS}s of its deadline"
        ) from exc
    raise AssertionError(f"{failure} ended with {ended!r} instead of raising its timeout")
