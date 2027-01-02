"""The one-shot exec whose command a sibling exec kills: its run within its timeout and its output bound.

For a provider whose execs run inside a container and are killed through a sibling exec
(:mod:`~tai42_kit.sandbox.exec_group_scripts`). The provider reads a one-shot exec's output to
its end into a :class:`~tai42_kit.sandbox.exec_bounds.OneShotOutput`, and :func:`run_one_shot`
runs that read until it ends, the exec's ``timeout_seconds`` passes or its output passes the
exec output bound, whichever first. Both stops run one kill, after which the read goes on to
count the output still on its way: at the timeout the output is no longer kept and the timeout
counts what the exec produced, as the contract's
:class:`~tai42_contract.sandbox.SandboxExecTimeoutError` states; at the bound the kept output
stays and the exec's real exit status is returned, its result marked truncated.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox.exec_bounds import OneShotOutput
from tai42_kit.sandbox.exec_kill import KillResult, kill_for_failure, report_cleanup_kill
from tai42_kit.utils.uncancellable_wait import wait_through_cancellation

logger = logging.getLogger(__name__)


async def run_one_shot(
    run: Awaitable[int],
    output: OneShotOutput,
    *,
    timeout_seconds: float,
    kill: Callable[[], Awaitable[KillResult]],
    exec_id: str,
    grace_seconds: float,
    timeout_error: Callable[[], BaseException],
    exec_started: Callable[[BaseException], bool] = lambda exc: True,  # noqa: ARG005 - a predicate is asked about the error; the default answers alike for every one
) -> int:
    """Run ``run``, the read of exec ``exec_id``'s output into ``output`` to its end, and return its exit status.

    Returns the exit status ``run`` returns when it ends within the time. A run that fails, or a
    call that is cancelled, first, ends the exec through the cleanup kill ``kill()`` starts
    (:func:`~tai42_kit.sandbox.exec_kill.kill_for_failure`), unless ``exec_started`` says the
    exec never started, then raises that error.

    The timeout and the output bound share one stop (:func:`_stop`): the kill runs, and a kill
    after which nothing holds the exec's output lets the run go on to the output's end, for at
    most ``grace_seconds``, so the counts cover every byte the exec produced; a grace that
    passes first, or a run that fails, is noted as output the counts may miss. A kill that
    fails, or after which a process the command started still holds the output, cuts the run at
    once, and the kill is logged and noted
    (:func:`~tai42_kit.sandbox.exec_kill.report_cleanup_kill`).

    At the timeout ``output`` first stops keeping the output; the call then raises
    ``timeout_error()``, built once the counts are final, with the stop's notes. At the bound the
    call returns the exit status the exec ended with: the run's where it ended within the grace,
    else the one the kill read; where neither is known it raises :class:`SandboxError` saying
    so, never inventing a status. A cancellation of the call during the stop waits for the kill;
    one during the kill or the rest of the run cuts the run and raises, from the timeout at a
    timeout. A run cut by a cancellation of the call that had already failed has its error noted
    on the cancellation.
    """
    reading = asyncio.ensure_future(run)
    bound = asyncio.ensure_future(output.bound_passed.wait())
    try:
        await asyncio.wait([reading, bound], timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError as cancelled:
        read_error, _ = await _cut(reading)
        if read_error is not None:
            cancelled.add_note(f"the sandbox exec output read also failed: {read_error}")
        if exec_started(cancelled):
            await kill_for_failure(kill(), cancelled, exec_id)
        raise
    finally:
        bound.cancel()
    if reading.done():
        try:
            return reading.result()
        except BaseException as exc:
            if exec_started(exc):
                await kill_for_failure(kill(), exc, exec_id)
            raise
    if output.bound_passed.is_set():
        return await _end_at_bound(reading, kill=kill, exec_id=exec_id, grace_seconds=grace_seconds)
    output.stop_keeping()
    raise await _end_at_timeout(
        reading, kill=kill, exec_id=exec_id, grace_seconds=grace_seconds, timeout_error=timeout_error
    )


@dataclass
class _Stopped:
    """What the stop of an exec left: its notes, a cancellation of the call, the run's end and the kill's report."""

    notes: list[str]
    cancelled: asyncio.CancelledError | None
    read_error: BaseException | None
    read_status: int | None
    kill_status: int | None


async def _stop(
    reading: asyncio.Future[int],
    *,
    kill: Callable[[], Awaitable[KillResult]],
    exec_id: str,
    grace_seconds: float,
    trigger: str,
) -> _Stopped:
    """Kill the exec whose run is ``reading``, let the run reach the output's end within the grace, then cut it."""
    killing = asyncio.ensure_future(kill())
    cancelled = await wait_through_cancellation(killing)
    notes = report_cleanup_kill(killing, exec_id)
    kill_result = killing.result() if not killing.cancelled() and killing.exception() is None else None
    if cancelled is None and kill_result is not None and not kill_result.output_held:
        try:
            await asyncio.wait([reading], timeout=grace_seconds)
        except asyncio.CancelledError as exc:
            cancelled = exc
        else:
            if not reading.done():
                notes.append(
                    f"the {trigger}'s count may miss output: the read of the sandbox exec did not end within "
                    f"{grace_seconds:g}s of the kill"
                )
    read_status = reading.result() if reading.done() and not reading.cancelled() and not reading.exception() else None
    read_error, cut_cancelled = await _cut(reading)
    cancelled = cancelled or cut_cancelled
    if read_error is not None:
        notes.append(
            f"the {trigger}'s count may miss output: the read of the sandbox exec failed after the kill: {read_error}"
        )
    return _Stopped(
        notes=notes,
        cancelled=cancelled,
        read_error=read_error,
        read_status=read_status,
        kill_status=None if kill_result is None else kill_result.exit_code,
    )


async def _end_at_timeout(
    reading: asyncio.Future[int],
    *,
    kill: Callable[[], Awaitable[KillResult]],
    exec_id: str,
    grace_seconds: float,
    timeout_error: Callable[[], BaseException],
) -> BaseException:
    """Stop the exec the timeout passed; return the error the call raises: the timeout, or a cancellation it caused."""
    stopped = await _stop(reading, kill=kill, exec_id=exec_id, grace_seconds=grace_seconds, trigger="timeout")
    timeout = timeout_error()
    for note in stopped.notes:
        timeout.add_note(note)
    if stopped.cancelled is not None:
        stopped.cancelled.__cause__ = timeout
        return stopped.cancelled
    timeout.__cause__ = stopped.read_error
    return timeout


async def _end_at_bound(
    reading: asyncio.Future[int],
    *,
    kill: Callable[[], Awaitable[KillResult]],
    exec_id: str,
    grace_seconds: float,
) -> int:
    """Stop the exec whose output passed the bound, and return the exit status it ended with."""
    stopped = await _stop(reading, kill=kill, exec_id=exec_id, grace_seconds=grace_seconds, trigger="output bound")
    if stopped.cancelled is not None:
        for note in stopped.notes:
            stopped.cancelled.add_note(note)
        raise stopped.cancelled
    status = stopped.read_status if stopped.read_status is not None else stopped.kill_status
    if status is None:
        error = SandboxError(
            f"sandbox exec {exec_id} passed its output bound and was killed, and its exit status could not be read"
        )
        for note in stopped.notes:
            error.add_note(note)
        raise error from stopped.read_error
    for note in stopped.notes:
        logger.warning("sandbox exec %s stopped at its output bound: %s", exec_id, note)
    return status


async def _cut(reading: asyncio.Future[Any]) -> tuple[BaseException | None, asyncio.CancelledError | None]:
    """End the run ``reading`` here, unless it has ended, and wait for its end through a cancellation of the call.

    Returns the error the run ended with, if it ended with one, and the first cancellation of
    the call during the wait (:func:`~tai42_kit.utils.uncancellable_wait.wait_through_cancellation`).
    """
    reading.cancel()
    cancelled = await wait_through_cancellation(reading)
    if reading.cancelled():
        return None, cancelled
    return reading.exception(), cancelled
