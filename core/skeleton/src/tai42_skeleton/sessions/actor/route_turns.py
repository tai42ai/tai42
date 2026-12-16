"""An input turn's shaping before it starts and its state binding's end, for an input a conversation route delivered.

An input turn that answers to a route's message has the route's turn opened on its input before its ``turn.started``
write, under the identity the turn runs under: the thread's lines the session has not seen are read, then the route's
start program builds the whole input, the media it adds admitted to the input as the input act admits them, then the
route's binding runs over it. A start program that builds no input drops the input with no turn. A shaping that fails is
the turn's: its ``turn.started`` is written and the turn ends failed before the kind runs. A media the program added is
the input's while its turn starts on the shaped input, which the input record then holds; one the opening admitted
before it failed, or of an input whose turn does not start on it, goes back to its principal's pending life. The route
hands the turn the message and the lines as the last act before the kind runs. At the turn's end the input's binding
applies its updates over the turn's value where it ended clean, whichever holder ends it, and what they held for the
reply's outcome is settled on the turn's replies. A turn whose kind is not known to have run on the input — a lost
holder's turn ended ``worker lost``, one stopped before its kind ran, or one whose handing failed — has its handing
taken back: the message and the lines stay owed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue
from tai42_contract.sessions import SessionInput

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.actor.address_replies import input_address, reply_ids_of
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn, turn_principal
from tai42_skeleton.sessions.input_binding import BoundInput
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import unbind_input_media
from tai42_skeleton.sessions.log import LoggedEvent, turn_finals
from tai42_skeleton.sessions.media_binding import bind_input_media
from tai42_skeleton.sessions.queue import queued_input_messages
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, StartProgramError, route_turn_hooks

if TYPE_CHECKING:
    from tai42_skeleton.sessions.inputs import InputRecord
    from tai42_skeleton.sessions.route_turn import OpenedRouteTurn


@dataclass(frozen=True, slots=True)
class TurnShaping:
    """An input's shaping before its turn starts: the route's turn opened on it, or the failure the opening met.

    An input from no route has neither, and is handed as written; ``no_input`` marks one whose route's start program
    built none. ``admitted`` are the media the opening bound to the input that the written input does not carry.
    """

    written: SessionInput
    opened: OpenedRouteTurn | None = None
    failure: Exception | None = None
    no_input: bool = False
    admitted: tuple[str, ...] = ()

    async def unbind_admitted(self, input_id: str) -> None:
        """Return the media the opening bound to the input to their principal's pending life."""
        await unbind_input_media(input_id, self.admitted)

    @property
    def input(self) -> ShapedInput:
        """The input the turn is handed."""
        if self.opened is not None:
            return self.opened.input
        return ShapedInput(text=self.written.text, attachments=self.written.attachments)

    @property
    def bound(self) -> BoundInput | None:
        """The input bound to the route's state binding, ``None`` where the turn runs under none."""
        if self.opened is None or self.opened.binding is None:
            return None
        return BoundInput(self.opened.binding, self.opened.input)


async def shape_turn_input(held: HeldSession, row: InputRecord, identity: Any) -> TurnShaping:
    """Shape the input's turn under ``identity`` before it starts; a failure is held for the turn to end with.

    A media the opening bound before it failed goes back to pending before the failure is held.
    """
    written = SessionInput(text=row.text, attachments=row.attachments)
    address = input_address(row)
    if address is None or address.message_id is None:
        return TurnShaping(written)
    session_id = held.session_id
    admitted: list[str] = []

    async def admit_media(media_ids: Sequence[str]) -> None:
        admitted.extend(media_ids)
        try:
            await bind_input_media(
                held.record,
                row.input_id,
                media_ids,
                principal=turn_principal(held.record, identity),
                route_delivered=True,
            )
        except BadRequestError as exc:
            raise StartProgramError(f"start_expr built an input the session does not take: {exc}") from exc

    opening = RouteTurnOpening(
        session_id=session_id,
        route_name=address.route,
        message_id=address.message_id,
        body=written,
        read_queued=lambda: queued_input_messages(session_id),
        admit_media=admit_media,
    )
    try:
        with execution_identity_scope(identity):
            opened = await route_turn_hooks().open(opening)
    except Exception as exc:
        await unbind_input_media(row.input_id, admitted)
        return TurnShaping(written, failure=exc)
    if opened is None:
        return TurnShaping(written, no_input=True, admitted=tuple(admitted))
    return TurnShaping(written, opened=opened, admitted=tuple(admitted))


async def hand_route_turn(turn: RunningTurn, opened: OpenedRouteTurn | None) -> None:
    """Have the route hand the turn its message and the unseen lines, their files already placed.

    A handing that fails may stand written with no kind run on it: it is taken back before the failure goes on.
    """
    if opened is None:
        return
    try:
        await opened.hand()
    except Exception:
        await take_back_route_turn(turn)
        raise


def _turn_value(finals: list[LoggedEvent]) -> JsonValue:
    """The turn's value over its own ``finals``: the last's structured value, else its text, else ``""``."""
    if not finals:
        return ""
    data = finals[-1].data
    if data.get("structured") is not None:
        return data["structured"]
    text = data.get("text")
    return text if isinstance(text, str) else ""


async def end_turn_binding(held: HeldSession, turn: RunningTurn, *, clean: bool) -> None:
    """Apply the turn's binding's updates over its value where it ended ``clean``, then settle what they held.

    A failed update raises :class:`~tai42_skeleton.sessions.input_binding.InputBindingError`; what was held is settled
    whether the apply went through or raised.
    """
    bound = turn.bound
    if bound is None or turn.input_id is None:
        return
    finals = await turn_finals(held.session_id, turn.number)
    try:
        if clean:
            await bound.apply_updates(instance.app, _turn_value(finals), input_id=turn.input_id)
    finally:
        await _settle_held(turn, bound, reply_ids_of(held.session_id, finals))


async def _settle_held(turn: RunningTurn, bound: BoundInput, reply_ids: list[str]) -> None:
    """Settle, on ``reply_ids``, what the turn held for its reply's outcome; a turn that answers no route held none."""
    address = turn.address
    if bound.holds_outcome_updates and address is not None and address.message_id is not None:
        await route_turn_hooks().settle(address.message_id, reply_ids)


async def take_back_route_turn(turn: RunningTurn) -> None:
    """Take back the route's handing of the message of an input turn whose kind is not known to have run on it."""
    address = turn.address
    if address is not None and address.message_id is not None:
        await route_turn_hooks().take_back(address.message_id)


async def settle_lost_route_turn(held: HeldSession, turn: RunningTurn) -> None:
    """Settle, on the turn's replies, what the binding of an input turn whose holder was lost held."""
    bound = turn.bound
    if bound is None:
        return
    finals = await turn_finals(held.session_id, turn.number)
    await _settle_held(turn, bound, reply_ids_of(held.session_id, finals))


__all__ = [
    "TurnShaping",
    "end_turn_binding",
    "hand_route_turn",
    "settle_lost_route_turn",
    "shape_turn_input",
    "take_back_route_turn",
]
