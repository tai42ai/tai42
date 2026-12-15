"""The route's turn around an input turn a conversation route delivered: opened before the kind runs, closed at the end.

An input turn that answers to a route's message opens the route's turn on its input before its files are placed —
the route's binding may write the input —, has the route hand it the message and the thread's unseen lines as the
last act before the kind runs, and closes it at its end, over its value where it ended clean. A turn a lost holder
left, ended ``worker lost``, has its handing taken back: whether the kind ran it is unknown, so the lines stay owed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import JsonValue
from tai42_contract.agent_kinds import ResolvedInput
from tai42_contract.sessions import SessionInput

from tai42_skeleton.sessions.actor.address_replies import turn_reply_ids
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn
from tai42_skeleton.sessions.log import turn_finals
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, route_turn_hooks

if TYPE_CHECKING:
    from tai42_skeleton.sessions.route_turn import OpenedRouteTurn


async def open_route_turn(held: HeldSession, turn: RunningTurn, body: SessionInput) -> SessionInput:
    """Open the route's turn of an input turn its route delivered, kept on ``turn``; the input its binding left.

    An input from no route opens none and is returned as it is.
    """
    address = turn.address
    if address is None or address.message_id is None:
        return body
    opening = RouteTurnOpening(
        session_id=held.session_id, route_name=address.route, message_id=address.message_id, body=body
    )
    turn.route_turn = await route_turn_hooks().open(opening)
    return turn.route_turn.input


async def hand_route_turn(turn: RunningTurn, resolved: ResolvedInput) -> ResolvedInput:
    """Have the route hand the turn its message and the unseen lines; ``resolved`` with those lines."""
    if turn.route_turn is None:
        return resolved
    await turn.route_turn.hand()
    return resolved.model_copy(update={"unseen": turn.route_turn.unseen})


async def _turn_value(session_id: str, number: int) -> JsonValue:
    """The turn's value: its last own final's structured value where it reported one, else its text, else ``""``."""
    finals = await turn_finals(session_id, number)
    if not finals:
        return ""
    data = finals[-1].data
    if data.get("structured") is not None:
        return data["structured"]
    text = data.get("text")
    return text if isinstance(text, str) else ""


async def close_route_turn(held: HeldSession, turn: RunningTurn, *, clean: bool) -> None:
    """Close the turn's route turn, over its value where it ended ``clean``.

    A failed update raises :class:`~tai42_skeleton.sessions.route_turn.RouteBindingError`.
    """
    route_turn: OpenedRouteTurn | None = turn.route_turn
    if route_turn is None:
        return
    turn.route_turn = None
    value = await _turn_value(held.session_id, turn.number) if clean else None
    await route_turn.close(value, await turn_reply_ids(held.session_id, turn.number))


async def take_back_route_turn(turn: RunningTurn) -> None:
    """Take back the route's handing of the message of an input turn a lost holder left."""
    address = turn.address
    if address is not None and address.message_id is not None:
        await route_turn_hooks().take_back(address.message_id)


__all__ = ["close_route_turn", "hand_route_turn", "open_route_turn", "take_back_route_turn"]
