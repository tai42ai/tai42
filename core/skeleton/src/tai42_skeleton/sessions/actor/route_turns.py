"""An input turn's shaping before it starts and its state binding's end.

An input its door shaped at its fire was written with the input its turn is handed and the binding it runs under,
and is handed that input under that binding.

An input turn that answers to a route's message has the route's turn opened on its input before its ``turn.started``
write, under the identity the turn runs under: the thread's lines the session has not seen are read, then the route's
start program builds the whole input, then the route's binding runs over it, the input each leaves admitted as the
input act admits one, claiming no media: a media either adds is one the platform holds already, a record's staying
that record's. A start program that builds no input drops the input with no turn. A shaping that fails is the turn's:
its ``turn.started`` is written and the turn ends failed before the kind runs. The route hands the turn the message
and the lines as the last act before the kind runs. At the turn's end the input's binding applies its updates over the
turn's value where it ended clean, whichever holder ends it, and the route is told of the end, what they held for the
reply's outcome settled on the turn's replies. A turn whose kind is not known to have run on the input — a lost
holder's turn ended ``worker lost``, one stopped before its kind ran, or one whose handing failed — has its handing
taken back: the message and the lines stay owed.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue
from tai42_contract.sessions import SessionInput
from tai42_kit.utils.data.jq_util import current_user_of_record

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.sessions.actor.address_replies import input_address, reply_ids_of
from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn, turn_principal
from tai42_skeleton.sessions.input_admission import admit_input
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.log import LoggedEvent, turn_finals
from tai42_skeleton.sessions.queue import queued_input_messages
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, route_turn_hooks

if TYPE_CHECKING:
    from tai42_skeleton.sessions.inputs import InputRecord
    from tai42_skeleton.sessions.route_turn import OpenedRouteTurn


@dataclass(frozen=True, slots=True)
class TurnShaping:
    """An input's shaping before its turn starts: the route's turn opened on it, or the failure the opening met.

    An input from no route has neither, and is handed the input its door shaped at the enqueue, under the binding
    written with it, else the input as written; ``no_input`` marks one whose route's start program built none.
    """

    written: SessionInput
    opened: OpenedRouteTurn | None = None
    failure: Exception | None = None
    no_input: bool = False
    enqueued_input: ShapedInput | None = None
    enqueued_binding: InputBinding | None = None

    @property
    def input(self) -> ShapedInput:
        """The input the turn is handed."""
        if self.opened is not None:
            return self.opened.input
        if self.enqueued_input is not None:
            return self.enqueued_input
        return ShapedInput(text=self.written.text, attachments=self.written.attachments)

    @property
    def shaped(self) -> ShapedInput | None:
        """The input the record stores as shaped: the route's, else the one its door shaped at the enqueue."""
        return self.opened.shaped if self.opened is not None else self.enqueued_input

    @property
    def binding(self) -> InputBinding | None:
        """The state binding the turn runs under: the route's, else the one written at the enqueue."""
        return self.opened.binding if self.opened is not None else self.enqueued_binding

    @property
    def bound(self) -> BoundInput | None:
        """The input bound to the turn's state binding, ``None`` where the turn runs under none."""
        binding = self.binding
        return None if binding is None else BoundInput(binding, self.input)


async def shape_turn_input(held: HeldSession, row: InputRecord, identity: Any) -> TurnShaping:
    """Shape the input's turn under ``identity`` before it starts; a failure is held for the turn to end with."""
    written = SessionInput(text=row.text, attachments=row.attachments)
    address = input_address(row)
    if address is None or address.message_id is None:
        return TurnShaping(written, enqueued_input=row.shaped, enqueued_binding=row.binding)
    session_id = held.session_id
    principal = turn_principal(held.record, identity)

    async def admit(shaped: ShapedInput, admitted: Collection[str]) -> None:
        await admit_input(held.record, shaped, principal=principal, admitted=admitted)

    opening = RouteTurnOpening(
        session_id=session_id,
        route_name=address.route,
        message_id=address.message_id,
        body=written,
        read_queued=lambda: queued_input_messages(session_id),
        admit_input=admit,
    )
    try:
        with execution_identity_scope(identity):
            opened = await route_turn_hooks().open(opening)
    except Exception as exc:
        return TurnShaping(written, failure=exc)
    if opened is None:
        return TurnShaping(written, no_input=True)
    return TurnShaping(written, opened=opened)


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
    """Apply the turn's binding's updates over its value where it ended ``clean``, then end the route's side of it.

    The updates' jq reads the account the turn acts as in ``$current_user``, as the injections' did at its start. A
    turn that answers no route drops an ``on: outcome`` update unapplied. A failed update raises
    :class:`~tai42_skeleton.sessions.input_binding.InputBindingError`; the route's side ends whether the apply went
    through or raised, what was held settled there. A turn under no binding ends the route's side alone.
    """
    bound = turn.bound
    if bound is None or turn.input_id is None:
        await _settle(held, turn)
        return
    finals = await turn_finals(held.session_id, turn.number)
    try:
        if clean:
            with current_user_of_record(turn.principal):
                await bound.apply_updates(
                    instance.app,
                    _turn_value(finals),
                    input_id=turn.input_id,
                    answers_reply=_answered_message(turn) is not None,
                )
    finally:
        await _settle(held, turn, finals)


def _answered_message(turn: RunningTurn) -> str | None:
    """The id of the route's message the turn answers; ``None`` for a turn that answers no route."""
    address = turn.address
    return None if address is None else address.message_id


async def _settle(held: HeldSession, turn: RunningTurn, finals: list[LoggedEvent] | None = None) -> None:
    """End the route's side of the turn on its replies, its ``finals`` read here where not given.

    A turn that answers no route has none.
    """
    message_id = _answered_message(turn)
    if message_id is None:
        return
    if finals is None:
        finals = await turn_finals(held.session_id, turn.number)
    await route_turn_hooks().settle(message_id, reply_ids_of(held.session_id, finals))


async def take_back_route_turn(turn: RunningTurn) -> None:
    """Take back the route's handing of the message of an input turn whose kind is not known to have run on it."""
    message_id = _answered_message(turn)
    if message_id is not None:
        await route_turn_hooks().take_back(message_id)


async def settle_lost_route_turn(held: HeldSession, turn: RunningTurn) -> None:
    """End the route's side of an input turn whose holder was lost, what it held settled on its replies."""
    await _settle(held, turn)


__all__ = [
    "TurnShaping",
    "end_turn_binding",
    "hand_route_turn",
    "settle_lost_route_turn",
    "shape_turn_input",
    "take_back_route_turn",
]
