"""A session route's turn as its tests drive it: the route wired over the real record store, its thread's records.

The ``line`` route targets a session or an agent; the record store is the real one on the faked Redis and the states
facet a neutral one whose ambient context is the one the route's turn deposits. The records are those a read of the
thread meets on a channel thread, each address's own.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import replace
from typing import Any

from tai42_contract.conversations import ConversationRoute, TargetConversationConfig
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateAttach, StateBinding

from tai42_skeleton.conversations import route_turn as route_turn_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, TurnTarget
from tai42_skeleton.conversations.session_replies import SESSION_REPLY_PRINCIPAL
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.input_binding import BoundInput
from tai42_skeleton.sessions.input_shaping import ShapedLine
from tai42_skeleton.sessions.route_turn import OpenedRouteTurn, RouteTurnOpening
from tai42_skeleton.states.context import current_state_context

from ..tools._fake_states_facet import FakeStates, fake_app
from .conftest import (
    FakeChannel,
    FakeManager,
    _channel_route,
    _store,
    _wire,
    admits_no_media,
    admitted_by_the_act,
    serve_stores,
)
from .thread_records import THREAD, client_record, operator_record, session_reply_record, started_record

SESSION = "s-1"


class TurnStates(FakeStates):
    """The neutral states facet, its ambient context the one the route's turn deposits."""

    def context(self):
        return current_state_context()


class TargetConfigs:
    """The target configs, each serving ``binding``."""

    def __init__(self, binding: StateBinding | None) -> None:
        self._binding = binding

    async def get(self, target_kind, target_name):
        return TargetConversationConfig(target_kind=target_kind, target_name=target_name, state_binding=self._binding)


def session_route(target_kind: str = "session") -> ConversationRoute:
    """The ``line`` route: a ``session`` target naming :data:`SESSION`, or an ``agent`` target naming a template."""
    target_name = SESSION if target_kind == "session" else "helper"
    return _channel_route(target_kind=target_kind).model_copy(update={"target_name": target_name})  # type: ignore[arg-type]


def wire_session_route(
    monkeypatch,
    route: ConversationRoute,
    *,
    binding: StateBinding | None = None,
    states: FakeStates | None = None,
    channel: FakeChannel | None = None,
) -> FakeStates:
    """Serve ``route`` with its target configs serving ``binding``, under ``states`` (one holding a note by default).

    The reply's send and the reply window read ``channel``, a fresh one by default.
    """
    states = states if states is not None else TurnStates(record={"note": "n1"})
    channel = channel if channel is not None else FakeChannel()
    _wire(monkeypatch, serve_stores(FakeManager(route), target_configs=TargetConfigs(binding)), channel)
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))
    return states


def state_binding(**attach: Any) -> StateBinding:
    """A binding of one state, ``status`` unless ``attach`` names another."""
    attach.setdefault("state", "status")
    return StateBinding(states=[StateAttach(**attach)])


def address_of(thread: str) -> str:
    """The participant's address a channel thread names."""
    return thread.rsplit(":", 1)[1]


def client_message(
    message_id: str,
    at: float,
    *,
    status: str = "silent",
    target: TurnTarget | None = ("session", SESSION),
    target_action: str | None = "none",
    thread: str = THREAD,
    **over: Any,
) -> ConversationRecord:
    """A participant's message on ``thread`` with the outcome ``status`` names; an error's line is ``line <id>``."""
    if status == "error":
        over = {"answer": f"line {message_id}", **over}
    return client_record(
        message_id,
        at,
        status=status,
        target=target,
        target_action=target_action if target is not None else None,
        thread_id=thread,
        client_address=address_of(thread),
        **over,
    )


def delivered_message(message_id: str, at: float, **over: Any) -> ConversationRecord:
    """A message delivered as the session's input: ``silent``, its reply the session's, ``target_action`` ``none``."""
    return client_message(message_id, at, reply_pending=True, **over)


def started_message(
    message_id: str, at: float, *, session: str = SESSION, thread: str = THREAD, **over: Any
) -> ConversationRecord:
    """A message on ``thread`` whose turn handed the session's kind its input."""
    return started_record(
        message_id, at, session=session, thread_id=thread, client_address=address_of(thread), reply_pending=True, **over
    )


def operator_line(
    message_id: str,
    at: float,
    *,
    session: str | None = None,
    turn: str | None = None,
    thread: str = THREAD,
    **over: Any,
) -> ConversationRecord:
    """An ``operator`` record: a session's reply naming it (and the turn it answers), else a catalogue line."""
    fields: dict[str, Any] = {
        "answer": f"reply {message_id}" if session is not None else f"line {message_id}",
        "delivery_status": DeliveryStatus.DELIVERED,
        "turn_message_id": turn,
        "thread_id": thread,
        "client_address": address_of(thread),
        **over,
    }
    if session is None:
        return operator_record(message_id, at, operator_send=False, caller_principal=SESSION_REPLY_PRINCIPAL, **fields)
    return session_reply_record(message_id, at, session=session, **fields)


def session_reply(message_id: str, at: float, *, turn: str, session: str = SESSION) -> ConversationRecord:
    """A session's reply in its turn on ``turn``'s message."""
    return operator_line(message_id, at, session=session, turn=turn)


def operator_send(message_id: str, at: float, *, thread: str = THREAD) -> ConversationRecord:
    """An operator's hand send on ``thread``."""
    return operator_record(
        message_id,
        at,
        operator_send=True,
        answer=f"sent {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        thread_id=thread,
        client_address=address_of(thread),
    )


def turn_opening(
    message_id: str, text: str = "now", *, session: str = SESSION, queued: Iterable[str] = ()
) -> RouteTurnOpening:
    """The opening of ``session``'s turn on ``message_id``'s message, the ``queued`` messages' inputs waiting."""
    waiting = frozenset(queued)

    async def read_queued() -> frozenset[str]:
        return waiting

    return RouteTurnOpening(
        session_id=session,
        route_name="line",
        message_id=message_id,
        body=SessionInput(text=text),
        read_queued=read_queued,
        admit_input=admits_no_media,
    )


class MediaAdmission:
    """The input act's admission of a route's turn's input, the media it adds recorded per call, or refused."""

    def __init__(self, refusal: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.refusal = refusal

    async def __call__(self, body: SessionInput, admitted: Collection[str]) -> None:
        await admitted_by_the_act(body)
        added = [media_id for media_id in body.attachments if media_id not in admitted]
        if not added:
            return
        self.calls.append(added)
        if self.refusal is not None:
            raise BadRequestError(self.refusal)


def admitting(opening: RouteTurnOpening, admission: MediaAdmission) -> RouteTurnOpening:
    """``opening`` with ``admission`` admitting the input its turn shapes."""
    return replace(opening, admit_input=admission)


def bound_input(opened: OpenedRouteTurn) -> BoundInput:
    """The bound input ``opened``'s turn holds, as its holder applies the binding's updates at the turn's end."""
    assert opened.binding is not None
    return BoundInput(opened.binding, opened.input)


def said(lines: list[ShapedLine]) -> list[tuple[str, str]]:
    """Each line's role and content."""
    return [(line.role, line.content) for line in lines]


async def stored_record(message_id: str) -> ConversationRecord:
    """``message_id``'s record as the store holds it."""
    record = await _store().get_record(message_id)
    assert record is not None
    return record


def recorded_settles(monkeypatch) -> list[tuple[str, list[str]]]:
    """Each settle of what a turn held: its turn and the replies it read."""
    settled: list[tuple[str, list[str]]] = []

    async def settle(turn_id: str, read_replies: Callable[[], Awaitable[list[ConversationRecord]]]) -> None:
        settled.append((turn_id, [reply.message_id for reply in await read_replies()]))

    monkeypatch.setattr(route_turn_module, "settle_replied_turn_writes", settle)
    return settled
