"""A turn's stop: its calls in flight ended, its files' conversion among them, then ``kind.interrupt``.

The turn's asks are withdrawn at its end.

The first stop names a turn's causes: ``stop_turn`` writes its causes over a stop's before it, so each door stops a
turn only where it finds it not stopped. A stop that reaches a turn whose events have ended does nothing.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import WithdrawCause

from tai42_skeleton.sessions.actor.bridge import end_calls_of_turn
from tai42_skeleton.sessions.actor.held import RunningTurn

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The cause the engine's end writes: of a turn's end and its asks' withdrawal, an open work's loss, an input's drop.
ENGINE_GONE_CAUSE: WithdrawCause = "engine gone"


async def stop_turn(
    holder: Holder, turn: RunningTurn, cause: WithdrawCause = "stopped", *, ended_cause: str | None = None
) -> None:
    """Stop ``turn`` as ``stop`` does: its calls in flight ended, a bridge call's end written, then ``kind.interrupt``.

    ``cause`` is why the turn's end withdraws its pending asks, ``ended_cause`` the cause its ``turn.ended`` names,
    where one does. A turn whose events have ended is left to end as it went.
    """
    if turn.events_ended:
        return
    turn.stopped = True
    turn.stop_cause = cause
    turn.ended_cause = ended_cause
    await _end_calls_and_interrupt(holder, turn)


def stopped_at_engine_end(turn: RunningTurn) -> bool:
    """Mark ``turn`` stopped for the engine's end the kind reported, unless a door stopped it; whether it marked it."""
    if turn.stopped:
        return False
    turn.stopped = True
    turn.stop_cause = ENGINE_GONE_CAUSE
    turn.ended_cause = ENGINE_GONE_CAUSE
    return True


def engine_end_reported(turn: RunningTurn) -> bool:
    """Whether the kind reported its engine's end during ``turn``, its events still running."""
    return turn.engine_gone_message is not None and not turn.events_ended


def stop_due_at_engine_end(turn: RunningTurn) -> bool:
    """Whether ``turn`` is to be stopped for the engine's end the kind reported: no door stopped it, its events run."""
    return engine_end_reported(turn) and not turn.stopped


def stopped_or_due_at_engine_end(turn: RunningTurn) -> bool:
    """Whether ``turn`` is stopped, by a door or for the engine's end the kind reported, or is due that stop."""
    return turn.stopped or stop_due_at_engine_end(turn)


async def stop_turn_at_engine_end(holder: Holder, turn: RunningTurn) -> None:
    """Stop ``turn`` as ``stop`` does for the engine's end the kind reported during it, unless a door stopped it."""
    if stopped_at_engine_end(turn):
        await _end_calls_and_interrupt(holder, turn)


async def _end_calls_and_interrupt(holder: Holder, turn: RunningTurn) -> None:
    """End ``turn``'s calls in flight, a bridge call's end written, then call ``kind.interrupt``.

    A call's end the hold could not write raises here once every call has ended, as it reached the hold through the
    hold's child door. The wait is shielded from the holder's own cancel: that cancel ends the stop, never a call's
    end, and a call failing after it leaves no result of the wait unread.
    """
    calls = end_calls_of_turn(holder.held.bridge_calls, turn.number)
    ends = await asyncio.shield(asyncio.gather(*calls, return_exceptions=True))
    failure = next((end for end in ends if isinstance(end, BaseException)), None)
    if failure is not None:
        raise failure
    await holder.held.kind.interrupt(holder.runtime)


__all__ = [
    "ENGINE_GONE_CAUSE",
    "engine_end_reported",
    "stop_due_at_engine_end",
    "stop_turn",
    "stop_turn_at_engine_end",
    "stopped_at_engine_end",
    "stopped_or_due_at_engine_end",
]
