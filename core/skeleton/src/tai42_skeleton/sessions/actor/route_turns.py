"""The route's turn around an input turn a conversation route delivered: opened before the kind runs, closed at the end.

An input turn that answers to a route's message opens the route's turn on its input before its files are placed —
the route's binding may write the input —, has the route hand it the message and the thread's unseen lines as the
last act before the kind runs, and closes it at its end, over its value where it ended clean. A turn another holder
takes up and goes on with resumes the route's turn from its handing, for its end. The route's turn lives in the
turn's own task and is closed there on every path, the task's cancel included. A turn whose kind is not known to have
run on the input — a lost holder's turn ended ``worker lost``, one stopped before its kind ran, or one whose handing
failed — has its handing taken back: the message and the lines stay owed. A lost holder's turn first has what its
route's turn held for its reply's outcome settled on its replies.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import JsonValue
from tai42_contract.agent_kinds import ResolvedInput
from tai42_contract.sessions import SessionInput

from tai42_skeleton.sessions.actor.address_replies import reply_ids_of
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn
from tai42_skeleton.sessions.log import LoggedEvent, turn_finals
from tai42_skeleton.sessions.queue import queued_input_messages
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, RouteTurnResuming, route_turn_hooks

if TYPE_CHECKING:
    from tai42_skeleton.sessions.route_turn import OpenedRouteTurn


async def open_route_turn(held: HeldSession, turn: RunningTurn, body: SessionInput) -> OpenedRouteTurn | None:
    """Open the route's turn of an input turn its route delivered, kept on ``turn``; ``None`` for an input from none."""
    address = turn.address
    if address is None or address.message_id is None:
        return None
    session_id = held.session_id
    opening = RouteTurnOpening(
        session_id=session_id,
        route_name=address.route,
        message_id=address.message_id,
        body=body,
        read_queued=lambda: queued_input_messages(session_id),
    )
    opened = await route_turn_hooks().open(opening)
    turn.route_turn = opened
    return opened


async def hand_route_turn(turn: RunningTurn, opened: OpenedRouteTurn | None, resolved: ResolvedInput) -> ResolvedInput:
    """Have the route hand the turn its message and the unseen lines; ``resolved`` with those lines.

    A handing that fails may stand written with no kind run on it: it is taken back before the failure goes on.
    """
    if opened is None:
        return resolved
    try:
        await opened.hand()
    except Exception:
        await take_back_route_turn(turn)
        raise
    return resolved.model_copy(update={"unseen": opened.unseen})


async def resume_route_turn(held: HeldSession, turn: RunningTurn) -> None:
    """Resume, kept on ``turn``, the route's turn of an input turn its route delivered and another holder took up."""
    address = turn.address
    if address is None or address.message_id is None:
        return
    resuming = RouteTurnResuming(session_id=held.session_id, route_name=address.route, message_id=address.message_id)
    turn.route_turn = await route_turn_hooks().resume(resuming)


def _turn_value(finals: list[LoggedEvent]) -> JsonValue:
    """The turn's value over its own ``finals``: the last's structured value, else its text, else ``""``."""
    if not finals:
        return ""
    data = finals[-1].data
    if data.get("structured") is not None:
        return data["structured"]
    text = data.get("text")
    return text if isinstance(text, str) else ""


async def close_route_turn(held: HeldSession, turn: RunningTurn, *, clean: bool) -> None:
    """Close the turn's route turn, over its value where it ended ``clean``.

    A failed update raises :class:`~tai42_skeleton.sessions.route_turn.RouteBindingError`. Where the read of the
    turn's finals raises, the route's turn stays on ``turn`` for :func:`discard_route_turn`.
    """
    route_turn = turn.route_turn
    if route_turn is None:
        return
    finals = await turn_finals(held.session_id, turn.number)
    turn.route_turn = None
    await route_turn.close(_turn_value(finals) if clean else None, reply_ids_of(held.session_id, finals))


async def discard_route_turn(turn: RunningTurn) -> None:
    """Close the route's turn still open on ``turn``, which ended no other way, applying nothing."""
    route_turn = turn.route_turn
    if route_turn is None:
        return
    turn.route_turn = None
    await route_turn.close(None, [])


async def take_back_route_turn(turn: RunningTurn) -> None:
    """Take back the route's handing of the message of an input turn whose kind is not known to have run on it."""
    address = turn.address
    if address is not None and address.message_id is not None:
        await route_turn_hooks().take_back(address.message_id)


async def settle_lost_route_turn(held: HeldSession, turn: RunningTurn) -> None:
    """Settle, on the turn's replies, what the route's turn of an input turn whose holder was lost held."""
    address = turn.address
    if address is None or address.message_id is None:
        return
    finals = await turn_finals(held.session_id, turn.number)
    await route_turn_hooks().settle(address.message_id, reply_ids_of(held.session_id, finals))


__all__ = [
    "close_route_turn",
    "discard_route_turn",
    "hand_route_turn",
    "open_route_turn",
    "resume_route_turn",
    "settle_lost_route_turn",
    "take_back_route_turn",
]
