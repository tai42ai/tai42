"""The deadline checks of the sandbox conformance suite: what an exec's ``timeout_seconds`` does.

Each check drives a live :class:`~tai42_kit.sandbox.base.ManagedSandbox`'s execs through one
behaviour every consumer relies on: a read past the deadline of an exec ended within it (its
output past what the provider's transport buffers and a reader slower than any grace included),
a kill past the exec's deadline, a one-shot and an interactive exec's timeout, the output that
timeout counts, read or not, and the deadline's kill of an exec nothing reads and of one that
closed its output. An exec whose output a process it started still holds is
:mod:`~tai42_kit.sandbox.conformance_output_holder`'s.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

from tai42_contract.byte_text import byte_count_text
from tai42_contract.sandbox import (
    SandboxError,
    SandboxExecHandle,
    SandboxExecTimeoutError,
    SandboxSession,
    SandboxStreamChunk,
    SandboxStreamExit,
)

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_growing_deadline import (
    DeadlineCaseUnjudgedError,
    has_file_by,
    judge_at_growing_deadlines,
    remove_leftovers_and_read_clock,
    sleep_until,
)
from tai42_kit.sandbox.conformance_harness import (
    SandboxConformanceConfig,
    conformance_spec,
    has_file,
    output_bound_out_of_reach,
    read_file,
    remove_files,
    stop_descendant,
)

# The first ``timeout_seconds`` of the exec the kill-after-deadline case lets run past its deadline.
_KILLED_PAST_DEADLINE_TIMEOUT_SECONDS = 1.0

# The first ``timeout_seconds`` of the late-read cases' exec, which ends within it and is first
# read once half as long again has passed.
_LATE_READ_TIMEOUT_SECONDS = 2.0

# The file, in the session's working directory, an exec leaves once it has given all its output.
_GIVEN_MARKER = ".tai42-conformance-output-given"

# The late-read case's exec: it echoes its input, then ends.
_LATE_READ_ARGV = ("sh", "-c", f"cat; touch {_GIVEN_MARKER}")

# The stdout the large-output cases' execs write, never read before their deadline: past the
# 128KiB a provider's transport commonly takes ahead of its reader, so the exec's end sits behind
# output the provider has not taken yet, and within that plus one page, the smallest pipe (one its
# owner shrinks to a page; past a user's soft limit a host still gives a new pipe two pages), so
# an exec that writes all of it unread still ends.
_LARGE_OUTPUT_LEN = 132 * 1024

# The large-output late-read cases' exec, which writes the large output and ends.
_LARGE_OUTPUT_ARGV = ("sh", "-c", f"head -c {_LARGE_OUTPUT_LEN} /dev/zero; touch {_GIVEN_MARKER}")

# The slow-read case's reader pauses this long after each chunk of output until it has paused
# this long in all: far past the few seconds a provider commonly waits for an ended exec's stream
# to end, so only a provider that waits on the stream alone, never on its reader, gives it all.
_SLOW_READ_PAUSE_SECONDS = 0.5
_SLOW_READ_SECONDS = 8.0

# The ``timeout_seconds`` of the interactive-timeout case's exec, and the ``sleep`` it runs: the
# sleep outlives the deadline, and the bound below, many times over. The first deadline of the
# timeout-count cases' execs too.
_TIMED_OUT_EXEC_TIMEOUT_SECONDS = 1.0
_TIMED_OUT_EXEC_ARGV = ("sleep", "60")

# How long the interactive-timeout case's read of its exec's output, started past the deadline,
# gives the provider to raise the timeout: far less than the exec's sleep, so only a provider
# that kills the exec at its deadline meets it.
_TIMED_OUT_EXEC_END_SECONDS = 10.0

# The output the timeout-count case's exec echoes before its deadline, never read before the
# timeout raises.
_COUNTED_OUTPUT = b"conf-counted\n"

# The timeout-count case's exec: it echoes its first line of input and runs on.
_COUNTED_ARGV = ("sh", "-c", f"head -n 1; touch {_GIVEN_MARKER}; exec sleep 60")

# The first ``timeout_seconds`` of the unread-exec cases' exec, how long that exec sleeps once
# started (past its last deadline and the margin), and how long past its deadline the case gives
# a provider's kill before it looks whether the exec still runs.
_UNREAD_EXEC_TIMEOUT_SECONDS = 1.0
_UNREAD_EXEC_SLEEP_SECONDS = 60
_UNREAD_EXEC_MARGIN_SECONDS = 2.0

# The file, in the session's working directory, where the unread-exec cases' exec records its pid
# as it starts.
_UNREAD_STARTED_MARKER = ".tai42-conformance-unread-started"

# The one-shot exec that reads whether the unread-exec cases' exec still runs: exit 3 when it
# never started, 4 when it runs on (a process that ended and awaits its reaping is not running).
_UNREAD_PROBE_ARGV = (
    "sh",
    "-c",
    f'p=$(cat {_UNREAD_STARTED_MARKER}) || exit 3; test -e "/proc/$p" || exit 0; '
    'read -r s 2>/dev/null < "/proc/$p/stat" || exit 0; s=${s##*) }; test "${s%% *}" = Z && exit 0; exit 4',
)

# How long the kill-after-deadline case gives ``kill()`` plus the rest of the output to end.
# The exec's pipe-holding descendant outlives this bound many times over, so only a provider
# that ends the output at the kill — never at the holder's exit — meets it.
_KILLED_EXEC_END_SECONDS = 10.0

# The file, in the session's working directory, where the kill-after-deadline exec records
# its pipe-holding descendant's pid.
_PIPE_HOLDER_PIDFILE = ".tai42-conformance-pipe-holder"

# The kill-after-deadline exec: a descendant that leaves the process group (``setsid``) and
# holds the exec's stdout/stderr open, its pid recorded, then a ``cat`` the case kills.
_PIPE_HOLDER_ARGV = (
    "sh",
    "-c",
    f'setsid sleep 120 & echo "$!" > {_PIPE_HOLDER_PIDFILE}; echo conf-ready; exec cat',
)

# The exec that stops the pipe-holding descendant once the kill-after-deadline case is done.
_STOP_PIPE_HOLDER_ARGV = ("sh", "-c", f'kill -KILL "$(cat {_PIPE_HOLDER_PIDFILE})"')

# The file, in the session's working directory, where the one-shot timeout-count case's writer
# records how many bytes it has written so far, and the bytes it writes at a time: it writes a
# chunk, then records the new total, so a kill leaves the record at most one chunk short of
# what the writer produced.
_WRITTEN_RECORD = ".tai42-conformance-written"
_WRITTEN_CHUNK_LEN = 4096

# The one-shot timeout-count case's exec: it writes to its stdout without pause until its
# deadline's kill, recording its total after each chunk (write-then-``mv``, so a kill never
# leaves the record half written).
_RECORDED_WRITER_ARGV = (
    "sh",
    "-c",
    f"n=0; while :; do head -c {_WRITTEN_CHUNK_LEN} /dev/zero; n=$((n + {_WRITTEN_CHUNK_LEN})); "
    f'echo "$n" > {_WRITTEN_RECORD}.tmp && mv {_WRITTEN_RECORD}.tmp {_WRITTEN_RECORD}; done',
)

# The large-output timeout-count case's exec: as the one-shot case's writer, up to the large
# output, then it runs on past its deadline. However little of it the host's buffers take unread,
# the record says what the writer gave.
_LARGE_RECORDED_WRITER_ARGV = (
    "sh",
    "-c",
    f'n=0; while [ "$n" -lt {_LARGE_OUTPUT_LEN} ]; do head -c {_WRITTEN_CHUNK_LEN} /dev/zero; '
    f'n=$((n + {_WRITTEN_CHUNK_LEN})); echo "$n" > {_WRITTEN_RECORD}.tmp && '
    f"mv {_WRITTEN_RECORD}.tmp {_WRITTEN_RECORD}; done; exec sleep 60",
)


async def check_late_read_after_exit(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An interactive exec that ended within its deadline gives its output and exit however late it is read.

    The exec ends within its ``timeout_seconds`` and its output is first read once half as long
    again has passed: the read yields the whole output and one :class:`SandboxStreamExit`, never
    a :class:`SandboxExecTimeoutError`, since the exec was not running at its deadline. An exec
    that had not given its output by half its deadline leaves the case unjudged
    (:func:`_given_by_half_deadline`).
    """
    await _judge_late_read(
        sandbox, config, _LATE_READ_ARGV, _assert_echo_read_whole, what="the late-read case", stdin=b"conf-late\n"
    )


async def _assert_echo_read_whole(handle: SandboxExecHandle) -> None:
    """Read the output of ``handle``, the late-read case's exec, and assert it is the echo and the exit."""
    try:
        items = [item async for item in handle.output]
    except SandboxExecTimeoutError as exc:
        raise AssertionError("an exec that ended within its deadline timed out when read after it") from exc
    chunks = [item for item in items if isinstance(item, SandboxStreamChunk)]
    stdout = b"".join(chunk.data for chunk in chunks if chunk.stream == "stdout")
    if b"conf-late" not in stdout:
        raise AssertionError("an exec that ended within its deadline lost its output when read after it")
    if items[-1:] != [SandboxStreamExit(exit_code=0)]:
        raise AssertionError("an exec that ended within its deadline did not end with its exit when read after it")


async def _judge_late_read(
    sandbox: ManagedSandbox,
    config: SandboxConformanceConfig,
    argv: Sequence[str],
    read: Callable[[SandboxExecHandle], Awaitable[None]],
    *,
    what: str,
    stdin: bytes | None = None,
) -> None:
    """Run ``argv``, its whole input ``stdin`` where given, and ``read`` it once its deadline and half again has passed.

    The exec leaves :data:`_GIVEN_MARKER` as its last act; one that had not given its output by half
    its deadline leaves the case, ``what``, unjudged (:func:`_given_by_half_deadline`).
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, _GIVEN_MARKER)
            handle = await session.exec_start(list(argv), timeout_seconds=deadline_seconds)
            if stdin is not None:
                await handle.write_stdin(stdin)
                await handle.close_stdin()
            await _given_by_half_deadline(session, handle, started, deadline_seconds)
            await sleep_until(started + deadline_seconds * 1.5)
            await read(handle)

        await judge_at_growing_deadlines(_case, _LATE_READ_TIMEOUT_SECONDS, what)
    finally:
        await session.destroy()


async def _given_by_half_deadline(
    session: SandboxSession, handle: SandboxExecHandle, started: float, deadline_seconds: float
) -> None:
    """Leave the case unjudged, its exec killed, unless the exec left :data:`_GIVEN_MARKER` by half its deadline.

    The command's last act is the marker, then its exit, which it cannot mark: the half of the
    deadline left is the time that exit has to come before the deadline.
    """
    if not await has_file_by(session, _GIVEN_MARKER, started + deadline_seconds / 2):
        await handle.kill()
        raise DeadlineCaseUnjudgedError("its exec had not given all its output by half its deadline")


async def check_late_read_of_large_output(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An interactive exec that ended within its deadline gives all its output when read late, past its buffers too.

    The exec writes more stdout than a transport commonly takes ahead of its reader, then ends,
    well within its ``timeout_seconds``; its output is first read once that time has long
    passed. The exec was not running at its deadline, though its end sat behind output not
    taken yet: the read yields every byte it wrote and one :class:`SandboxStreamExit`, never a
    :class:`SandboxExecTimeoutError`.
    """
    await _assert_large_output_read_late(sandbox, config, pause_seconds=0.0, reading="read after it")


async def check_slow_read_of_large_output(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An interactive exec that ended within its deadline gives all its output to a reader slower than any grace.

    As :func:`check_late_read_of_large_output`, but the reader pauses after each chunk until it
    has spent :data:`_SLOW_READ_SECONDS` away from the output: however long the consumer takes
    between reads, the exec ended in time, so the read yields every byte it wrote and one
    :class:`SandboxStreamExit`, never a :class:`SandboxError`.
    """
    await _assert_large_output_read_late(
        sandbox, config, pause_seconds=_SLOW_READ_PAUSE_SECONDS, reading="read slowly after it"
    )


async def _assert_large_output_read_late(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig, *, pause_seconds: float, reading: str
) -> None:
    """Run the large-output exec, read it once its deadline has long passed, and assert it gave all its output.

    The reader pauses ``pause_seconds`` after each chunk until it has paused
    :data:`_SLOW_READ_SECONDS` in all; ``reading`` says how it read, in the failures. An exec
    that had not given its output by half its deadline leaves the case unjudged
    (:func:`_given_by_half_deadline`).
    """

    async def _read(handle: SandboxExecHandle) -> None:
        await _assert_read_whole(handle, pause_seconds=pause_seconds, reading=reading)

    await _judge_late_read(sandbox, config, _LARGE_OUTPUT_ARGV, _read, what=f"the large-output case {reading}")


async def _assert_read_whole(handle: SandboxExecHandle, *, pause_seconds: float, reading: str) -> None:
    """Read ``handle``'s output, pausing ``pause_seconds`` after each chunk, and assert it is the whole of it."""
    items: list[SandboxStreamChunk | SandboxStreamExit] = []
    paused = 0.0
    try:
        async for item in handle.output:
            items.append(item)
            if pause_seconds and paused < _SLOW_READ_SECONDS:
                await asyncio.sleep(pause_seconds)
                paused += pause_seconds
    except SandboxError as exc:
        failed = "timed out" if isinstance(exc, SandboxExecTimeoutError) else f"raised {exc!r}"
        raise AssertionError(
            f"an exec that ended within its deadline, its output past its transport's buffer, {failed} when {reading}"
        ) from exc
    stdout_len = sum(
        len(item.data) for item in items if isinstance(item, SandboxStreamChunk) and item.stream == "stdout"
    )
    if stdout_len != _LARGE_OUTPUT_LEN:
        raise AssertionError(
            f"an exec that ended within its deadline gave {stdout_len} of the {_LARGE_OUTPUT_LEN} stdout bytes"
            f" it wrote when {reading}"
        )
    if items[-1:] != [SandboxStreamExit(exit_code=0)]:
        raise AssertionError(
            "an exec that ended within its deadline, its output past its transport's buffer,"
            f" did not end with its exit when {reading}"
        )


async def check_kill_after_deadline(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """A killed interactive exec ends promptly with one exit item, past its deadline included.

    Once ``kill()`` has returned, the kill ended the exec: the rest of its output ends with one
    :class:`SandboxStreamExit` and raises no :class:`SandboxExecTimeoutError`, though its
    ``timeout_seconds`` has passed and a descendant that left its process group still holds its
    stdout/stderr open. The exec is still running when it is killed, so every provider knows
    its status: the case asserts the exit item, never the :class:`SandboxError` a provider
    raises when it cannot read an exec's status. The case then stops that descendant itself,
    since a provider whose execs run as host processes leaves it running past the session. An
    exec that gave no output before its deadline leaves the case unjudged.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, _PIPE_HOLDER_PIDFILE)
            handle = await session.exec_start(list(_PIPE_HOLDER_ARGV), timeout_seconds=deadline_seconds)
            output = handle.output
            first: SandboxStreamChunk | SandboxStreamExit | None = None
            try:
                first = await _first_item_by(output, started + deadline_seconds)
                if first is None:
                    await handle.kill()
                    raise DeadlineCaseUnjudgedError("its exec gave no output before its deadline")
                await _assert_killed_exec_ends_with_one_exit(handle, output, first, deadline_seconds)
            finally:
                if first is not None or await has_file(session, _PIPE_HOLDER_PIDFILE):
                    await stop_descendant(session, _STOP_PIPE_HOLDER_ARGV, "kill-after-deadline")

        await judge_at_growing_deadlines(_case, _KILLED_PAST_DEADLINE_TIMEOUT_SECONDS, "the kill-after-deadline case")
    finally:
        await session.destroy()


async def _first_item_by(
    output: AsyncIterator[SandboxStreamChunk | SandboxStreamExit], deadline: float
) -> SandboxStreamChunk | SandboxStreamExit | None:
    """``output``'s first item, or ``None`` when none came before ``deadline``, a time of the running loop's clock."""
    try:
        async with asyncio.timeout_at(deadline):
            return await anext(output)
    except (TimeoutError, SandboxExecTimeoutError):
        return None


async def _assert_killed_exec_ends_with_one_exit(
    handle: SandboxExecHandle,
    output: AsyncIterator[SandboxStreamChunk | SandboxStreamExit],
    first: SandboxStreamChunk | SandboxStreamExit,
    deadline_seconds: float,
) -> None:
    """Let ``handle``'s exec pass its deadline, the ``first`` item of its ``output`` read, kill it; one exit ends it."""
    await asyncio.sleep(deadline_seconds * 1.5)
    try:
        async with asyncio.timeout(_KILLED_EXEC_END_SECONDS):
            await handle.kill()
            rest = [item async for item in output]
    except SandboxExecTimeoutError as exc:
        raise AssertionError("an exec killed past its deadline ended in a timeout, not its exit item") from exc
    except TimeoutError as exc:
        raise AssertionError(
            f"a killed exec's output did not end within {_KILLED_EXEC_END_SECONDS}s while a descendant held its pipes"
        ) from exc
    items = [first, *rest]
    exits = [item for item in items if isinstance(item, SandboxStreamExit)]
    if len(exits) != 1 or not isinstance(items[-1], SandboxStreamExit):
        raise AssertionError("an exec killed past its deadline did not end with one exit item")


async def check_exec_timeout(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An ``exec`` past its ``timeout_seconds`` is killed and raises :class:`SandboxExecTimeoutError`."""
    session = await sandbox.create_session(conformance_spec(config))
    try:
        try:
            await session.exec(["sleep", "5"], timeout_seconds=0.2)
        except SandboxExecTimeoutError:
            pass
        else:
            raise AssertionError("an exec past its timeout was not killed")
    finally:
        await session.destroy()


async def check_exec_timeout_counts_output(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An ``exec``'s timeout counts every byte the exec produced, those still on their way at the kill included.

    The exec writes to its stdout without pause until its deadline's kill, recording its total
    after each chunk, so output is still on its way to the provider as the deadline passes:
    :class:`SandboxExecTimeoutError` counts no stderr and at least the recorded total, at most
    one chunk more, the chunk the kill may have cut before its record. A writer that recorded
    nothing by the kill leaves the case unjudged.
    """
    with output_bound_out_of_reach(sandbox):
        session = await sandbox.create_session(conformance_spec(config))
        try:

            async def _case(deadline_seconds: float) -> None:
                await remove_files(session, _WRITTEN_RECORD)
                try:
                    await session.exec(list(_RECORDED_WRITER_ARGV), timeout_seconds=deadline_seconds)
                except SandboxExecTimeoutError as exc:
                    timeout = exc
                else:
                    raise AssertionError("an exec writing past its timeout was not killed")
                _assert_counted_within_a_chunk(timeout, await _written(session))

            await judge_at_growing_deadlines(_case, _TIMED_OUT_EXEC_TIMEOUT_SECONDS, "the one-shot timeout-count case")
        finally:
            await session.destroy()


async def check_interactive_exec_timeout(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An interactive exec still running at its ``timeout_seconds`` is killed and its ``output`` raises.

    The exec sleeps far past its deadline and its output is first read once the deadline has
    passed: the read raises :class:`SandboxExecTimeoutError` within a bound shorter than the
    sleep, never an exit item and never a wait on the sleep.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:
        handle = await session.exec_start(list(_TIMED_OUT_EXEC_ARGV), timeout_seconds=_TIMED_OUT_EXEC_TIMEOUT_SECONDS)
        await asyncio.sleep(_TIMED_OUT_EXEC_TIMEOUT_SECONDS * 1.5)
        try:
            async with asyncio.timeout(_TIMED_OUT_EXEC_END_SECONDS):
                items = [item async for item in handle.output]
        except SandboxExecTimeoutError:
            return
        except TimeoutError as exc:
            raise AssertionError(
                f"an interactive exec running past its deadline was not killed: its output did not raise"
                f" its timeout within {_TIMED_OUT_EXEC_END_SECONDS}s"
            ) from exc
        raise AssertionError(
            f"an interactive exec running past its deadline was not killed: its output ended with {items[-1:]!r}"
            " instead of raising its timeout"
        )
    finally:
        await session.destroy()


async def check_interactive_timeout_counts_output(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An interactive exec's timeout counts the output the exec produced before its kill, read or not.

    The exec echoes a line, leaves :data:`_GIVEN_MARKER` and runs on, its output never read until
    the deadline has passed: the read raises :class:`SandboxExecTimeoutError` whose stdout and
    stderr lengths are that line's and none. An exec that had not left the marker by the
    deadline's kill leaves the case unjudged.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, _GIVEN_MARKER)
            handle = await session.exec_start(list(_COUNTED_ARGV), timeout_seconds=deadline_seconds)
            await handle.write_stdin(_COUNTED_OUTPUT)
            await sleep_until(started + deadline_seconds * 1.5)
            timeout = await _timeout_of(handle)
            if not await has_file(session, _GIVEN_MARKER):
                raise DeadlineCaseUnjudgedError("its exec had not given its output by its deadline")
            counted = (timeout.stdout_len, timeout.stderr_len)
            if counted != (len(_COUNTED_OUTPUT), 0):
                raise AssertionError(
                    f"an interactive exec's timeout counted stdout {byte_count_text(counted[0])} and stderr"
                    f" {byte_count_text(counted[1])}"
                    f" of the {len(_COUNTED_OUTPUT)} stdout bytes it produced before its kill"
                ) from timeout

        await judge_at_growing_deadlines(_case, _TIMED_OUT_EXEC_TIMEOUT_SECONDS, "the timeout-count case")
    finally:
        await session.destroy()


async def check_interactive_timeout_counts_large_output(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An interactive exec's timeout counts its output past what its transport buffers, never read.

    The exec writes up to more stdout than a transport commonly takes ahead of its reader,
    recording its total after each chunk, then runs on past its deadline, its output never read
    until the deadline has passed: the read raises :class:`SandboxExecTimeoutError` counting no
    stderr and at least the recorded total, at most one chunk more, the bytes the provider had
    not taken by the kill included. A writer that recorded nothing by the kill leaves the case
    unjudged.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, _WRITTEN_RECORD)
            handle = await session.exec_start(list(_LARGE_RECORDED_WRITER_ARGV), timeout_seconds=deadline_seconds)
            await sleep_until(started + deadline_seconds * 1.5)
            timeout = await _timeout_of(handle)
            _assert_counted_within_a_chunk(timeout, await _written(session))

        await judge_at_growing_deadlines(_case, _TIMED_OUT_EXEC_TIMEOUT_SECONDS, "the large-output timeout-count case")
    finally:
        await session.destroy()


async def _written(session: SandboxSession) -> int:
    """The total a recorded writer recorded; a writer that recorded nothing leaves its case unjudged."""
    record = await read_file(session, _WRITTEN_RECORD)
    if record is None:
        raise DeadlineCaseUnjudgedError("its writer recorded no output before its deadline")
    return int(record)


def _assert_counted_within_a_chunk(timeout: SandboxExecTimeoutError, written: int) -> None:
    """Assert ``timeout`` counts no stderr and at least ``written`` stdout bytes, at most one chunk more."""
    counted = (timeout.stdout_len, timeout.stderr_len)
    if not (written <= counted[0] <= written + _WRITTEN_CHUNK_LEN and counted[1] == 0):
        raise AssertionError(
            f"an exec's timeout counted stdout {byte_count_text(counted[0])} and stderr {byte_count_text(counted[1])}"
            f" of the {written} to {written + _WRITTEN_CHUNK_LEN} stdout bytes it produced before its kill"
        ) from timeout


async def _timeout_of(handle: SandboxExecHandle) -> SandboxExecTimeoutError:
    """The timeout the output of ``handle``, an exec running past its deadline, raises within the bound."""
    try:
        async with asyncio.timeout(_TIMED_OUT_EXEC_END_SECONDS):
            items = [item async for item in handle.output]
    except SandboxExecTimeoutError as exc:
        return exc
    except TimeoutError as exc:
        raise AssertionError(
            f"an interactive exec running past its deadline did not raise its timeout within"
            f" {_TIMED_OUT_EXEC_END_SECONDS}s"
        ) from exc
    raise AssertionError(
        f"an interactive exec running past its deadline ended with {items[-1:]!r} instead of raising its timeout"
    )


def _unread_exec_argv() -> list[str]:
    """The unread-exec case's exec: it records its pid as it starts, then sleeps past its deadline."""
    return ["sh", "-c", f'echo "$$" > {_UNREAD_STARTED_MARKER}; exec sleep {_UNREAD_EXEC_SLEEP_SECONDS}']


def _output_closing_exec_argv() -> list[str]:
    """The closed-output case's exec: the unread-exec case's, its stdout and stderr closed once it has started."""
    return [
        "sh",
        "-c",
        f'echo "$$" > {_UNREAD_STARTED_MARKER}; exec >/dev/null 2>&1; exec sleep {_UNREAD_EXEC_SLEEP_SECONDS}',
    ]


async def check_unread_exec_killed_at_deadline(sandbox: ManagedSandbox, config: SandboxConformanceConfig) -> None:
    """An interactive exec nothing reads is killed at its ``timeout_seconds`` all the same.

    The exec records its pid as it starts, then sleeps far past its deadline. Its output is never
    read: once the deadline, and a margin, have passed, a one-shot exec finds the exec started
    and no longer running, so it was killed at its deadline, never by a read.
    """
    await _assert_unread_exec_killed_at_deadline(sandbox, config, _unread_exec_argv(), "nothing read")


async def check_output_closed_exec_killed_at_deadline(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An interactive exec that closed its output, its command running on, is killed at its deadline.

    The exec records its pid as it starts, closes its stdout and stderr, then sleeps far past its
    deadline; its output is never read. The end of its output is not the end of the exec: once
    the deadline, and a margin, have passed, a one-shot exec finds the exec started and no longer
    running, so it was killed at its deadline.
    """
    await _assert_unread_exec_killed_at_deadline(sandbox, config, _output_closing_exec_argv(), "that closed its output")


async def _assert_unread_exec_killed_at_deadline(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig, argv: list[str], what: str
) -> None:
    """Run the unread exec ``argv``, which records its pid, and assert its deadline killed it.

    ``what`` names the exec in the failure of one that ran on past its deadline. An exec that
    never recorded its pid had not started by the deadline's kill: the case is unjudged.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, _UNREAD_STARTED_MARKER)
            handle = await session.exec_start(argv, timeout_seconds=deadline_seconds)
            try:
                await sleep_until(started + deadline_seconds + _UNREAD_EXEC_MARGIN_SECONDS)
                probe = await session.exec(list(_UNREAD_PROBE_ARGV), timeout_seconds=30)
            finally:
                await handle.kill()
            if probe.exit_code == 3:
                raise DeadlineCaseUnjudgedError("its exec never left its start marker")
            if probe.exit_code == 4:
                raise AssertionError(
                    f"an interactive exec {what} was not killed at its deadline: it still ran"
                    f" {_UNREAD_EXEC_MARGIN_SECONDS}s past it"
                )
            if probe.exit_code != 0:
                raise AssertionError(
                    f"the unread-exec case's marker probe exited {probe.exit_code}: {probe.stderr.strip()}"
                )

        await judge_at_growing_deadlines(_case, _UNREAD_EXEC_TIMEOUT_SECONDS, f"the unread-exec case {what}")
    finally:
        await session.destroy()
