"""A turn's stop: its bridge calls in flight ended, then ``kind.interrupt``; its asks are withdrawn at its end."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from tai42_contract.agent_kinds import WithdrawCause

from tai42_skeleton.sessions.actor.bridge import end_calls_of_turn
from tai42_skeleton.sessions.actor.held import RunningTurn

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def stop_turn(holder: Holder, turn: RunningTurn, cause: WithdrawCause = "stopped") -> None:
    """Stop ``turn`` as ``stop`` does: its bridge calls in flight ended, their ends written, then ``kind.interrupt``.

    ``cause`` is why the turn's end withdraws its pending asks. A call's end the hold could not write raises here
    once every call has ended, as it reached the hold through the hold's child door. The wait is shielded from the
    holder's own cancel: that cancel ends the stop, never a call's end, and a call failing after it leaves no result
    of the wait unread.
    """
    turn.stopped = True
    turn.stop_cause = cause
    calls = end_calls_of_turn(holder.held.bridge_calls, turn.number)
    ends = await asyncio.shield(asyncio.gather(*calls, return_exceptions=True))
    failure = next((end for end in ends if isinstance(end, BaseException)), None)
    if failure is not None:
        raise failure
    await holder.held.kind.interrupt(holder.runtime)


__all__ = ["stop_turn"]
