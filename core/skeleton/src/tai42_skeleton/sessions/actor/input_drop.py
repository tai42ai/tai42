"""An input's drop: taken in the write of its ``input.dropped``, its command done there where it owes nothing.

An input that answers to no address owes it nothing, and so does one its route's start program built none for (``no
input``) or one a newer message of its thread took the place of before its turn started (``superseded``); every other
drop owes its address the ``unavailable`` line, its command done once that is sent. The route of a dropped input owes
its message no turn's reply: the handing is taken back in the drop's write, so a take-back that fails drops nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from tai42_skeleton.sessions.actor.address_replies import input_address
from tai42_skeleton.sessions.actor.failure import Ending
from tai42_skeleton.sessions.inputs import read_input_in
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.route_turn import route_turn_hooks
from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

#: The cause of the drop of an input whose route's start program built none.
NO_INPUT_CAUSE: Final = "no input"

#: The cause of the drop of an input a newer message of its thread took the place of before its turn started.
SUPERSEDED_CAUSE: Final = "superseded"

_ANSWERED_BY_NOTHING: Final = frozenset({NO_INPUT_CAUSE, SUPERSEDED_CAUSE})


def dropping(holder: Holder, command: Command, cause: str) -> Ending:
    """The ending that drops the input, read in the write: taken in the same write as its ``input.dropped``.

    The command is done in that write where the input owes its address nothing, else once its line is sent
    (:func:`~tai42_skeleton.sessions.actor.address_replies.finish_answered`).
    """

    async def ending(write: SessionWrite) -> None:
        row = await read_input_in(write, command.payload["input_id"])
        await write.take(command.id, holder.held.token)
        await write.append(holder.held.session_id, 0, "input.dropped", {**row.echo(), "cause": cause})
        if row.reply_to is None or cause in _ANSWERED_BY_NOTHING:
            await write.done(command.id)
        address = input_address(row)
        if address is not None and address.message_id is not None:
            await route_turn_hooks().take_back(address.message_id)

    return ending


__all__ = ["NO_INPUT_CAUSE", "SUPERSEDED_CAUSE", "dropping"]
