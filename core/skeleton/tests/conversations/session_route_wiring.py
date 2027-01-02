"""A session route's turn as its tests drive it: the route wired over the real record store, its thread's records.

The ``line`` route targets a session or an agent; the record store is the real one on the faked Redis and the states
facet a neutral one whose ambient context is the one the route's turn deposits. The records are those a read of the
thread meets on a channel thread, each address's own.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversations import ConversationRoute, ConversationTargetKind, TargetConversationConfig
from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionInput, SessionRecord
from tai42_contract.states import StateAttach, StateBinding

from tai42_skeleton.conversations import route_turn as route_turn_module
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, TurnTarget
from tai42_skeleton.conversations.session_replies import SESSION_REPLY_PRINCIPAL
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.sessions.input_admission import admit_input
from tai42_skeleton.sessions.input_binding import BoundInput
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.route_turn import OpenedRouteTurn, RouteTurnOpening
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.service.service import StatesService

from ..tools._fake_states_facet import FakeStates, fake_app
from .conftest import (
    FakeChannel,
    FakeManager,
    _channel_route,
    _store,
    _wire,
    serve_stores,
)
from .thread_records import THREAD, client_record, operator_record, session_reply_record, started_record

SESSION = "s-1"


class TurnStates(FakeStates):
    """The neutral states facet, its ambient context the one the route's turn deposits."""

    def context(self):
        return current_state_context()


class TargetConfigs:
    """The target configs, each serving ``binding`` and linking its participants' addresses where ``multichannel``."""

    def __init__(self, binding: StateBinding | None, *, multichannel: bool = False) -> None:
        self._binding = binding
        self._multichannel = multichannel

    async def get(self, target_kind, target_name):
        return TargetConversationConfig(
            target_kind=target_kind,
            target_name=target_name,
            multichannel=self._multichannel,
            state_binding=self._binding,
        )


def session_route(target_kind: ConversationTargetKind = "session") -> ConversationRoute:
    """The ``line`` route: a ``session`` target naming :data:`SESSION`, or an ``agent`` target naming a template."""
    target_name = SESSION if target_kind == "session" else "helper"
    return _channel_route(target_kind=target_kind).model_copy(update={"target_name": target_name})


def serve_session_route(
    monkeypatch,
    route: ConversationRoute,
    *,
    states: FakeStates | StatesService,
    binding: StateBinding | None = None,
    channel: FakeChannel | None = None,
    multichannel: bool = False,
) -> None:
    """Serve ``route`` with its target configs serving ``binding``, under ``states``.

    The reply's send and the reply window read ``channel``, a fresh one by default; the input act's admission reads a
    media store holding no media.
    """
    channel = channel if channel is not None else FakeChannel()
    _wire(
        monkeypatch,
        serve_stores(FakeManager(route), target_configs=TargetConfigs(binding, multichannel=multichannel)),
        channel,
    )
    serve_media(monkeypatch, _HoldsNoMedia())
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))


def wire_session_route(
    monkeypatch,
    route: ConversationRoute,
    *,
    binding: StateBinding | None = None,
    states: FakeStates | None = None,
    channel: FakeChannel | None = None,
    multichannel: bool = False,
) -> FakeStates:
    """Serve ``route`` (:func:`serve_session_route`) under ``states``, one holding a note by default; return them."""
    states = states if states is not None else TurnStates(record={"note": "n1"})
    serve_session_route(monkeypatch, route, states=states, binding=binding, channel=channel, multichannel=multichannel)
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
        admit_input=admitted_by_the_act,
    )


# The session a route's turn delivers to, as the input act's admission reads it: its kind registered nowhere, so it
# reads no images.
_SESSION_RECORD = SessionRecord.model_construct(id=SESSION, owner="alice", kind="neutral")


async def admitted_by_the_act(shaped: ShapedInput, admitted: Collection[str]) -> None:
    """The input act's admission of ``shaped`` as a route-delivered input of :data:`SESSION`, acting as alice."""
    await admit_input(_SESSION_RECORD, shaped, principal="alice", admitted=admitted)


class _HoldsNoMedia:
    """The media store the input act's admission reads, holding no media."""

    async def get(self, media_id: str) -> object | None:
        return None


def serve_media(monkeypatch: pytest.MonkeyPatch, media: object) -> None:
    """Have the input act's admission read its media from ``media``, a store answering ``get``."""
    monkeypatch.setattr(media_claims, "get_conversations_manager", lambda: SimpleNamespace(media_meta=media))


async def alice_s_upload(store: InboundMediaMetaStore, media_id: str) -> float | None:
    """Store ``media_id`` as alice's pending upload of the media door, before its horizon; its horizon."""
    await store.put(
        media_id,
        mime="text/plain",
        size=5,
        sha256="abc",
        filename="notes.txt",
        kind=MediaKind.DOCUMENT,
        storage_path=f"inbound-media/{media_id}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + 1000,
        owner_principal="alice",
    )
    return await store.score(media_id)


class MediaAdmission:
    """The input act's admission of a route's turn's input over a media store it serves, holding every media as a
    channel's ingest bound it to its message, or none; the media each admission looks up recorded per call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, held: bool = True) -> None:
        self.calls: list[list[str]] = []
        self._held = held
        self._looked_up: list[str] = []
        serve_media(monkeypatch, self)

    async def get(self, media_id: str) -> object | None:
        self._looked_up.append(media_id)
        if not self._held:
            return None
        return SimpleNamespace(media_id=media_id, pending=False, owner_principal=None, kind=None)

    async def score(self, media_id: str) -> float | None:
        """A media bound to its message carries no horizon that has come."""
        return None

    async def __call__(self, shaped: ShapedInput, admitted: Collection[str]) -> None:
        looked_up: list[str] = []
        self._looked_up = looked_up
        try:
            await admitted_by_the_act(shaped, admitted)
        finally:
            if looked_up:
                self.calls.append(looked_up)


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
