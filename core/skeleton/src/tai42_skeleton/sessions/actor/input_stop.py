"""A route's stop naming the input it delivered: the turn that input started stopped, or the input dropped.

The stop ends the turn the input started where it runs or waits, drops the input ``superseded`` where it still waits
untaken on the queue, its address sent nothing, and does nothing where the turn has ended. A stop pending when the
input's turn would start is read in the ``turn.started`` write, as a pending ``fail`` is: the input is dropped there,
no ``turn.started``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.sessions.actor.engine_step import EngineStep
from tai42_skeleton.sessions.actor.input_drop import SUPERSEDED_CAUSE, dropping
from tai42_skeleton.sessions.actor.turn_stop import stop_turn
from tai42_skeleton.sessions.queue import Command, input_stop, queued_input
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder


async def execute_input_stop(holder: Holder, command: Command) -> None:
    """The route's ``stop`` naming an input: taken and done, the input dropped where queued, else its turn stopped."""
    held = holder.held
    input_id = command.payload["input_id"]
    turn = held.turn
    running = turn is not None and turn.input_id == input_id
    async with held.fenced() as write:
        await write.take(command.id, held.token)
        await write.done(command.id)
        if not running:
            queued = await queued_input(write, held.session_id, input_id)
            if queued is not None:
                await dropping(holder, queued, SUPERSEDED_CAUSE)(write)
    if running and turn is not None and not turn.stopped:
        await stop_turn(holder, turn)


async def superseded_at_turn_start(holder: Holder, write: SessionWrite, command: Command, step: EngineStep) -> bool:
    """Drop the input in its ``turn.started`` ``write`` where a route's stop names it; whether it dropped it.

    The stop is taken and done in that write where its holder had not yet executed it.
    """
    held = holder.held
    stop = await input_stop(held.session_id, command.payload["input_id"], write)
    if stop is None:
        return False
    await step.ending(dropping(holder, command, SUPERSEDED_CAUSE))(write)
    if stop.taken_at is None:
        await write.take(stop.id, held.token)
        await write.done(stop.id)
    return True


__all__ = ["execute_input_stop", "superseded_at_turn_start"]
