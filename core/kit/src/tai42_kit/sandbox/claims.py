"""The ledger's claims: one shape for every hold a key or a prepared environment takes.

A claim is a token and an expiry, taken ``SET NX PX`` for the claim's timeout and renewed every
third of it by its holder while it holds; every write of the holder is fenced by the token. A
hold names what holds it — a create, a prepare, an act or the retention — and every hold is over
work in flight, ended by its holder's fenced write or, where its work raised, its abort. The exit
finishes though the holder is cancelled, for at most the claim's timeout from the work's end or,
where the holder is cancelled while its work runs, from that cancel, the dying work and the exit
sharing that time; past it what still runs is cancelled and the exit's outcome is unknown; the
cancellation is then raised, the errors met noted on it. A caller that meets
a hold it does not take waits and reads again; only a hold nobody renews lapses.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox.uncancellable_wait import wait_through_cancellation

logger = logging.getLogger(__name__)

# The pause between two reads of a key a hold over work in flight is on.
HOLD_WAIT_SECONDS: Final[float] = 0.05


class HoldKind(StrEnum):
    """What holds a key or a prepared environment."""

    CREATE = "create"
    PREPARE = "prepare"
    ACT = "act"
    RETENTION = "retention"


@dataclass(frozen=True)
class Hold:
    """One hold as the ledger stores it: its kind and its token."""

    kind: HoldKind
    token: str

    def encode(self) -> str:
        """The stored value, ``<kind>|<token>``."""
        return f"{self.kind.value}|{self.token}"

    @classmethod
    def decode(cls, value: str) -> Hold:
        """Read a stored value back; a value of another shape is a corrupt ledger."""
        kind, sep, token = value.partition("|")
        if not sep or not token:
            raise ValueError(f"sandbox ledger hold value {value!r} is not '<kind>|<token>'")
        return cls(kind=HoldKind(kind), token=token)


def new_token() -> str:
    """A fresh claim token."""
    return uuid.uuid4().hex


def timeout_ms(timeout_seconds: float) -> int:
    """A claim's timeout in the milliseconds ``PX`` takes, at least one."""
    return max(1, int(timeout_seconds * 1000))


class ClaimLostError(SandboxError):
    """A claim's holder found the claim no longer its own while its work ran or at its release."""


class ClaimExitUnansweredError(SandboxError):
    """A claim's exit did not end within the claim's timeout; what it wrote is not known."""


async def run_held[T](
    work: Callable[[], Awaitable[T]],
    *,
    renew: Callable[[], Awaitable[bool]],
    release: Callable[[T], Awaitable[bool]],
    abort: Callable[[], Awaitable[object]],
    discard: Callable[[T], Awaitable[None]] | None = None,
    timeout_seconds: float,
    what: str,
) -> T:
    """Run ``work`` under its claim, renewed every third of ``timeout_seconds``, then one exit, and return its result.

    The exit is ``release`` of the work's result or, where the work failed, was cancelled or its
    claim was lost, ``abort``. A release that changed nothing ``discard``s the result and is a
    :class:`ClaimLostError`. A cancellation of the caller cancels the work once; from that
    cancellation, or with none from the work's end, to the exit's end every cancellation is held
    back for at most ``timeout_seconds``, the dying work and the exit sharing that time, past which
    what still runs is cancelled and the exit's outcome is unknown
    (:class:`ClaimExitUnansweredError`). The first cancellation is then raised, the work's error and
    the exit's noted on it; with none, the exit's error is raised, the work's as its context, or
    else the work's error.
    """
    loop = asyncio.get_running_loop()
    lost = asyncio.Event()
    work_task = asyncio.ensure_future(work())
    renewal = asyncio.create_task(
        _renew_while_running(renew, work_task, lost, timeout_seconds=timeout_seconds, what=what),
        name=f"tai-sandbox-claim-renewal:{what}",
    )
    cancelled: asyncio.CancelledError | None = None
    try:
        await asyncio.wait([work_task])
    except asyncio.CancelledError as error:
        cancelled = error
        # A second cancel would land inside the dying work's own cleanup.
        if not work_task.cancelling():
            work_task.cancel()
    deadline = loop.time() + timeout_seconds
    cancelled = _first(cancelled, await wait_through_cancellation(work_task, until=deadline))
    renewal.cancel()
    cancelled = _first(cancelled, await wait_through_cancellation(renewal, until=deadline))

    succeeded = not work_task.cancelled() and work_task.exception() is None
    failure = None if succeeded else _work_failure(work_task, lost=lost.is_set(), cancelled=cancelled, what=what)
    exit_task = asyncio.ensure_future(
        _release(work_task.result(), release, discard, what=what) if succeeded else abort()
    )
    cancelled = _first(cancelled, await wait_through_cancellation(exit_task, until=deadline))
    if exit_task.cancelled():
        exit_error = ClaimExitUnansweredError(
            f"the exit of {what} did not end within its claim's timeout; what it wrote is not known"
        )
    else:
        exit_error = exit_task.exception()
    _raise_failed(cancelled, failure, exit_error, what=what)
    return work_task.result()


def _work_failure(
    work_task: asyncio.Task[Any], *, lost: bool, cancelled: asyncio.CancelledError | None, what: str
) -> BaseException | None:
    """What a work that returned no result failed with; ``None`` where the holder's cancellation ended it."""
    if lost:
        died_with = None if work_task.cancelled() else work_task.exception()
        if died_with is None:
            return ClaimLostError(f"the claim of {what} was lost while its work ran")
        return _lost_after(
            f"the claim of {what} was lost while its work ran; the work then failed as it stopped: {died_with!r}",
            died_with,
        )
    if work_task.cancelled():
        return None if cancelled is not None else asyncio.CancelledError()
    return work_task.exception()


def _lost_after(message: str, error: BaseException) -> ClaimLostError:
    """A lost claim that met ``error``: it rides as the context, never the cause, so the lost claim keeps its kind."""
    lost = ClaimLostError(message)
    lost.__context__ = error
    return lost


def _raise_failed(
    cancelled: asyncio.CancelledError | None,
    failure: BaseException | None,
    exit_error: BaseException | None,
    *,
    what: str,
) -> None:
    """Raise the holder's cancellation with the errors met noted; else the exit's error; else the work's failure."""
    if cancelled is not None:
        if failure is not None and not isinstance(failure, asyncio.CancelledError):
            cancelled.add_note(f"{what} had failed before its abort: {failure!r}")
        if exit_error is not None:
            cancelled.add_note(f"the exit of {what} failed under the cancellation: {exit_error!r}")
        raise cancelled
    if exit_error is not None:
        if failure is not None:
            # The work's failure rides as the context, never the cause: the exit's error keeps its own kind.
            exit_error.__context__ = failure
        raise exit_error
    if failure is not None:
        raise failure


def _first(kept: asyncio.CancelledError | None, met: asyncio.CancelledError | None) -> asyncio.CancelledError | None:
    return kept if kept is not None else met


async def _renew_while_running(
    renew: Callable[[], Awaitable[bool]],
    work_task: asyncio.Task[Any],
    lost: asyncio.Event,
    *,
    timeout_seconds: float,
    what: str,
) -> None:
    """Renew the claim every third of its timeout; a renewal that finds it lost or raises sets ``lost``.

    It then cancels the work, unless the work is already cancelled.
    """
    while True:
        await asyncio.sleep(timeout_seconds / 3)
        try:
            held = await renew()
        except Exception:
            logger.error("sandbox claim renewal failed for %s; the work stops", what, exc_info=True)
            held = False
        else:
            if not held:
                logger.error("sandbox claim lost for %s; the work stops", what)
        if not held:
            lost.set()
            if not work_task.cancelling():
                work_task.cancel()
            return


async def _release[T](
    result: T,
    release: Callable[[T], Awaitable[bool]],
    discard: Callable[[T], Awaitable[None]] | None,
    *,
    what: str,
) -> None:
    if await release(result):
        return
    reason = f"the hold of {what} was lost before its release"
    lost = ClaimLostError(reason)
    if discard is not None:
        try:
            await discard(result)
        except Exception as error:
            lost = _lost_after(f"{reason}; the discard of its result failed: {error!r}", error)
    raise lost
