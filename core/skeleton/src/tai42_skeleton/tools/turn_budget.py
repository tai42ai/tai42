"""The single arming point for the synchronous turn budget.

Every tool call, whichever door makes it, goes through the one ``ToolBinding.run_tool``
seam, whose dispatch scope arms the budget through :func:`turn_budget`.

The window is a bounded run of the budget's seconds (:mod:`tai42_kit.utils.run_bound`), which
alone cuts the turn: a little ahead of the budget's end, so the turn may handle the cut as its
own failure. Work the window cannot hold — a fleet recycle roll — is carried outside it, and the
work the turn owes runs at the bound's exit, after the window closed.

Re-entrancy: only the OUTERMOST tool call of a turn opens a window. A nested call (a nested tool
dispatch mid-turn) would be cut later than the run it is a part of, so it runs under that run's
bound: the outer window bounds the whole turn rather than each nested call resetting the clock,
and so does the bound of any other run that would cut the turn sooner. A detached run (no live caller) and an unset
budget both run unbounded.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import RunBound, bounded_run, run_bound

from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.settings.turn import turn_settings


@dataclass(frozen=True, slots=True)
class _TurnWindow:
    """The bound a turn's budget window runs as, and the seconds it was opened with."""

    bound: RunBound
    seconds: float


# The window the outermost tool call of a turn holds; ``None`` outside one.
_turn_window: ContextVar[_TurnWindow | None] = ContextVar("tai42_turn_window", default=None)

_PARKED_QUESTION_ATTR = "tai42_parked_question"


def mark_parked_question(exc: BaseException, interaction_id: str, question: str, sensitive: bool) -> None:
    """Stamp the pending question on a cancellation unwinding out of a parked answer wait.

    The turn-budget expiry cancels the awaited turn; when that cancellation is
    unwinding out of an ``ask`` answer wait it carries the pending question here
    so the ``TurnTimeoutError`` can name what the turn was killed waiting on. A
    ``sensitive`` question is stamped too, but its text is redacted in the expiry
    message so a credential prompt never reaches the error string.
    """
    setattr(exc, _PARKED_QUESTION_ATTR, (interaction_id, question, sensitive))


def spent_budget_error(escape: BaseException) -> TurnTimeoutError | None:
    """The error the turn's caller gets where ``escape`` is the turn's spent budget ending it; ``None`` for any other.

    ``escape`` is the budget's own cancellation unwinding, or the ``TimeoutError`` it became. The error names the
    question the turn was cut waiting on, the text of a sensitive one redacted. A detached run
    is no turn of the budget.
    """
    window = _turn_window.get()
    if window is None or not window.bound.timed_out() or in_detached_run():
        return None
    if not isinstance(escape, asyncio.CancelledError | TimeoutError):
        return None
    spent = f"turn exceeded the {window.seconds:g}s turn timeout"
    cancelled = escape if isinstance(escape, asyncio.CancelledError) else escape.__cause__
    parked = getattr(cancelled, _PARKED_QUESTION_ATTR, None)
    if parked is None:
        return TurnTimeoutError(spent)
    interaction_id, question, sensitive = parked
    return TurnTimeoutError(
        f"{spent} while waiting on an unanswered question (interaction {interaction_id}): "
        f"{'[sensitive question]' if sensitive else question}"
    )


@asynccontextmanager
async def turn_budget() -> AsyncIterator[None]:
    """Arm the turn budget around the wrapped tool execution, for the OUTERMOST call.

    Reads ``TAI_TURN_TIMEOUT_SECONDS`` at call time. Runs the body unwrapped when the
    budget is unset or the run is detached (no live caller), and under the bound already around
    it when that one cuts sooner, an outer call's window included. Otherwise the body runs as a
    bounded run of ``timeout`` seconds, whose owed work runs once the window closed, on return
    and on expiry alike. Expiry cancels the awaiting turn: a turn that handles the cut leaves
    with its own error or value, and one that does not raises a loud, typed ``TurnTimeoutError``.
    A builtin ``TimeoutError`` this window did not cause passes through unchanged. The
    cancel reaches only the awaited coroutine: a synchronous tool body offloaded to a worker
    thread cannot be interrupted and may run to completion in the background after the caller
    has been answered.
    """
    timeout = turn_settings().timeout_seconds
    if timeout is None or in_detached_run():
        yield
        return
    around = run_bound()
    window_token = None
    try:
        async with bounded_run(timeout) as bound:
            if bound is not around:
                window_token = _turn_window.set(_TurnWindow(bound, timeout))
            yield
    except TimeoutError as exc:
        spent = None if window_token is None else spent_budget_error(exc)
        if spent is not None:
            raise spent from None
        raise
    finally:
        if window_token is not None:
            _turn_window.reset(window_token)
