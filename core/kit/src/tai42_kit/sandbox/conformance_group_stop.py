"""The group-stop checks of the sandbox conformance suite: a stop kills what the command left in its group.

A command's process group outlives the command's own process while a process the command
started is still in it. Each check runs a command that starts such a process, which leaves a
start marker as its first act, holds the exec's output and leaves a late marker only once it
has outlived every bound the check sets, and then exits at once; it then stops the exec past
that exit, by its deadline, a one-shot's or an interactive exec's, or by ``kill()``, and asserts
the stop killed that process: the exec stops as its stop says, never noting a holder of its
output, and once the process's time has passed, a one-shot exec finds its start marker and not
its late one. A deadline case judges only once its start marker was found by its deadline, and
the kill case only once its line was read by its deadline; a case whose exec had not got there
is unjudged and runs again at twice its deadline.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from tai42_contract.sandbox import SandboxExecTimeoutError, SandboxSession, SandboxStreamChunk, SandboxStreamExit

from tai42_kit.sandbox.base import ManagedSandbox
from tai42_kit.sandbox.conformance_growing_deadline import (
    DeadlineCaseUnjudgedError,
    has_file_by,
    judge_at_growing_deadlines,
    remove_leftovers_and_read_clock,
    sleep_until,
)
from tai42_kit.sandbox.conformance_harness import SandboxConformanceConfig, conformance_spec
from tai42_kit.sandbox.exec_kill import OUTPUT_HELD_NOTE

# The first ``timeout_seconds`` of the deadline cases' execs.
_LEFT_IN_GROUP_TIMEOUT_SECONDS = 1.0

# The first ``timeout_seconds`` of the kill case's exec: far past every bound of the case.
_LEFT_IN_GROUP_KILL_TIMEOUT_SECONDS = 30.0

# How far the sleep of the process the command leaves in its group lasts past every other bound
# of its case, and how long past its late marker's latest time the cases look for that marker.
_LEFT_IN_GROUP_MARGIN_SECONDS = 2.0

# The line the process the command leaves in its group writes once it has left its start marker.
_LEFT_IN_GROUP_READY = b"conf-left-ready\n"

# How long the kill case waits, once it has read the left process's line, for the command's own
# process to have exited before it kills the exec.
_LEFT_IN_GROUP_EXITED_SECONDS = 0.5

# How long the cases give a stop, and the rest of the output, to end the exec: well within the
# sleep of the process the command left, so only a stop that kills it meets the bound.
_LEFT_IN_GROUP_END_SECONDS = 2.0


def _markers(case: str) -> tuple[str, str]:
    """The start and late markers, in the session's working directory, of the ``case`` case's exec."""
    return (f".tai42-conformance-left-{case}-started", f".tai42-conformance-left-{case}-late")


def _left_in_group_script(case: str) -> str:
    """The ``case`` case's command: it leaves a process in its group and exits.

    The process it leaves holds the exec's output, leaves the start marker, writes a line, sleeps
    the seconds of the script's first argument, then leaves the late marker.
    """
    started, late = _markers(case)
    return f'(touch {started}; echo {_LEFT_IN_GROUP_READY.decode().strip()}; sleep "$1"; touch {late}) & exit 0'


def _left_in_group_argv(case: str, sleep_seconds: float) -> list[str]:
    """The ``case`` case's exec, the process its command leaves sleeping ``sleep_seconds``."""
    return ["sh", "-c", _left_in_group_script(case), "sh", f"{sleep_seconds}"]


def _deadline_case_sleep_seconds(deadline_seconds: float) -> float:
    """The sleep of a deadline case's left process: past its deadline and the stop's end bound."""
    return deadline_seconds + _LEFT_IN_GROUP_END_SECONDS + _LEFT_IN_GROUP_MARGIN_SECONDS


def _kill_case_sleep_seconds() -> float:
    """The sleep of the kill case's left process: past the wait for its command's exit and the kill's end bound."""
    return _LEFT_IN_GROUP_EXITED_SECONDS + _LEFT_IN_GROUP_END_SECONDS + _LEFT_IN_GROUP_MARGIN_SECONDS


def _left_in_group_probe_argv(case: str) -> list[str]:
    """The one-shot exec reading the ``case`` case's markers: 3 if its left process never started, 4 if it ran on."""
    started, late = _markers(case)
    return ["sh", "-c", f"test -e {started} || exit 3; test -e {late} && exit 4; exit 0"]


async def check_one_shot_deadline_kills_what_the_command_left_in_its_group(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An ``exec`` whose command exited, leaving a process in its group holding its output, is killed at its deadline.

    The exec is running while that process holds its output, so at its deadline it raises
    :class:`SandboxExecTimeoutError`, within :data:`_LEFT_IN_GROUP_END_SECONDS` of it, noting no
    holder of its output: the deadline's stop killed the process, which never leaves its late
    marker.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, *_markers("one-shot"))
            sleep_seconds = _deadline_case_sleep_seconds(deadline_seconds)
            async with _start_marker_look(session, "one-shot", started + deadline_seconds) as start_look:
                try:
                    async with asyncio.timeout(deadline_seconds + _LEFT_IN_GROUP_END_SECONDS):
                        result = await session.exec(
                            _left_in_group_argv("one-shot", sleep_seconds), timeout_seconds=deadline_seconds
                        )
                except SandboxExecTimeoutError as exc:
                    _assert_no_holder_noted(exc, "a one-shot exec")
                except TimeoutError as exc:
                    raise AssertionError(
                        "a one-shot exec whose command left a process in its group did not raise its timeout"
                        f" within {_LEFT_IN_GROUP_END_SECONDS}s of its deadline"
                    ) from exc
                else:
                    raise AssertionError(
                        "a one-shot exec whose command left a process in its group holding its output returned"
                        f" exit {result.exit_code} instead of raising its timeout"
                    )
                await _found_start_marker_by_deadline(start_look)
            await _assert_left_process_killed(
                session, "one-shot", started + deadline_seconds + sleep_seconds, "by a one-shot exec's deadline"
            )

        await judge_at_growing_deadlines(_case, _LEFT_IN_GROUP_TIMEOUT_SECONDS, "the one-shot group-stop case")
    finally:
        await session.destroy()


async def check_interactive_deadline_kills_what_the_command_left_in_its_group(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """An interactive exec whose command exited, leaving a process in its group, is killed at its deadline.

    As :func:`check_one_shot_deadline_kills_what_the_command_left_in_its_group`, for an exec
    started with ``exec_start`` and read to its end: its output raises the timeout, noting no
    holder of its output, and the process never leaves its late marker.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            started = await remove_leftovers_and_read_clock(session, *_markers("interactive"))
            sleep_seconds = _deadline_case_sleep_seconds(deadline_seconds)
            async with _start_marker_look(session, "interactive", started + deadline_seconds) as start_look:
                handle = await session.exec_start(
                    _left_in_group_argv("interactive", sleep_seconds), timeout_seconds=deadline_seconds
                )
                try:
                    try:
                        async with asyncio.timeout(deadline_seconds + _LEFT_IN_GROUP_END_SECONDS):
                            items = [item async for item in handle.output]
                    except SandboxExecTimeoutError as exc:
                        _assert_no_holder_noted(exc, "an interactive exec")
                    except TimeoutError as exc:
                        raise AssertionError(
                            "an interactive exec whose command left a process in its group did not raise its"
                            f" timeout within {_LEFT_IN_GROUP_END_SECONDS}s of its deadline"
                        ) from exc
                    else:
                        raise AssertionError(
                            "an interactive exec whose command left a process in its group holding its output"
                            f" ended with {items[-1:]!r} instead of raising its timeout"
                        )
                finally:
                    await handle.kill()
                await _found_start_marker_by_deadline(start_look)
            await _assert_left_process_killed(
                session,
                "interactive",
                started + deadline_seconds + sleep_seconds,
                "by an interactive exec's deadline",
            )

        await judge_at_growing_deadlines(_case, _LEFT_IN_GROUP_TIMEOUT_SECONDS, "the interactive group-stop case")
    finally:
        await session.destroy()


async def check_kill_kills_what_the_command_left_in_its_group(
    sandbox: ManagedSandbox, config: SandboxConformanceConfig
) -> None:
    """A ``kill()`` once the command has exited kills the process it left in its group, and ends the output.

    The exec's command exits, leaving a process in its group that holds its output and writes a
    line; once the line is read and the command has exited, ``kill()`` returns and the output
    ends with one exit item within :data:`_LEFT_IN_GROUP_END_SECONDS`, and the process never
    leaves its late marker. An exec whose line had not come by its deadline leaves the case
    unjudged.
    """
    session = await sandbox.create_session(conformance_spec(config))
    try:

        async def _case(deadline_seconds: float) -> None:
            await remove_leftovers_and_read_clock(session, *_markers("kill"))
            sleep_seconds = _kill_case_sleep_seconds()
            handle = await session.exec_start(
                _left_in_group_argv("kill", sleep_seconds), timeout_seconds=deadline_seconds
            )
            output = handle.output
            try:
                await _read_ready_line(output, deadline_seconds)
            except DeadlineCaseUnjudgedError:
                await handle.kill()
                raise
            ready = asyncio.get_running_loop().time()
            await asyncio.sleep(_LEFT_IN_GROUP_EXITED_SECONDS)
            try:
                async with asyncio.timeout(_LEFT_IN_GROUP_END_SECONDS):
                    await handle.kill()
                    rest = [item async for item in output]
            except TimeoutError as exc:
                raise AssertionError(
                    "a kill() of an exec whose command left a process in its group did not end its output"
                    f" within {_LEFT_IN_GROUP_END_SECONDS}s"
                ) from exc
            exits = [item for item in rest if isinstance(item, SandboxStreamExit)]
            if len(exits) != 1 or rest[-1:] != exits:
                raise AssertionError(
                    "a kill() of an exec whose command left a process in its group did not end its output"
                    f" with one exit item: {rest[-1:]!r}"
                )
            await _assert_left_process_killed(session, "kill", ready + sleep_seconds, "by kill()")

        await judge_at_growing_deadlines(_case, _LEFT_IN_GROUP_KILL_TIMEOUT_SECONDS, "the kill group-stop case")
    finally:
        await session.destroy()


async def _read_ready_line(
    output: AsyncIterator[SandboxStreamChunk | SandboxStreamExit], deadline_seconds: float
) -> None:
    """Read ``output`` up to the left process's line; unjudged when the exec's ``deadline_seconds`` came first."""
    read = b""
    try:
        async with asyncio.timeout(deadline_seconds):
            while _LEFT_IN_GROUP_READY not in read:
                item = await anext(output)
                if isinstance(item, SandboxStreamChunk):
                    if item.stream == "stdout":
                        read += item.data
                    continue
                raise AssertionError(
                    "an exec whose command left a process in its group holding its output ended"
                    f" with {item!r} before it was killed"
                )
    except (TimeoutError, SandboxExecTimeoutError) as exc:
        raise DeadlineCaseUnjudgedError("its exec had not written its line by its deadline") from exc


@contextlib.asynccontextmanager
async def _start_marker_look(session: SandboxSession, case: str, by: float) -> AsyncIterator[asyncio.Task[bool]]:
    """A look, running beside the block, for the ``case`` case's start marker by ``by``, a time of the loop's clock.

    The look is ended where the block leaves it unawaited.
    """
    look = asyncio.create_task(has_file_by(session, _markers(case)[0], by))
    try:
        yield look
    finally:
        look.cancel()
        await asyncio.gather(look, return_exceptions=True)


async def _found_start_marker_by_deadline(start_look: asyncio.Task[bool]) -> None:
    """Leave the case unjudged where ``start_look`` did not find its start marker by the exec's deadline."""
    if not await start_look:
        raise DeadlineCaseUnjudgedError("its exec had not got its left process started by its deadline")


def _assert_no_holder_noted(timeout: SandboxExecTimeoutError, what: str) -> None:
    """Fail when ``timeout`` notes a holder of the output: the stop was to kill every process holding it."""
    if OUTPUT_HELD_NOTE in getattr(timeout, "__notes__", ()):
        raise AssertionError(
            f"{what} whose command left a process in its group timed out noting that a process still"
            " held its output: its deadline's stop did not kill that process"
        ) from timeout


async def _assert_left_process_killed(session: SandboxSession, case: str, late_by: float, how: str) -> None:
    """Once the ``case`` case's left process would have left its late marker, assert it did not.

    ``late_by`` is the latest time, of the running loop's clock, a left process that ran on would
    have left its late marker; ``how`` names the stop in the failure. A start marker missing
    leaves the case unjudged: its exec never got the process started before the stop.
    """
    await sleep_until(late_by + _LEFT_IN_GROUP_MARGIN_SECONDS)
    probe = await session.exec(_left_in_group_probe_argv(case), timeout_seconds=30)
    if probe.exit_code == 3:
        raise DeadlineCaseUnjudgedError("its exec never got the process it leaves in its group started")
    if probe.exit_code == 4:
        raise AssertionError(
            f"a process an exec's command left in its group was not killed {how}: it ran on and left its late marker"
        )
    if probe.exit_code != 0:
        raise AssertionError(
            f"the {case} group-stop case's marker probe exited {probe.exit_code}: {probe.stderr.strip()}"
        )
