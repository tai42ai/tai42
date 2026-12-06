"""A session-kind route's turn: the message delivered as an input of its session, or refused from the catalogue.

An ``agent`` target's address goes to the session the address -> session map gives it (a linked person's addresses
to one), a ``session`` target's every address to the one session it names; the input carries the route's door and
key and the route and the sender's address as its ``reply_to``. A message no session took is the route's failed turn
of the address: ``rejected_unsupported_type`` for its content, ``unavailable`` for every other refusal.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.conversations import ReplyTexts
from tai42_contract.errors import UnavailableError
from tai42_contract.interactions import MediaItem, MediaKind
from tai42_contract.sessions import SessionInput, SessionOrigin

from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, LimitReachedError, NotFoundError
from tai42_skeleton.operations.sessions.address_sessions import AddressClaim
from tai42_skeleton.states.context import current_state_context

from .conftest import FakeChannel, FakeManager, _channel_route, _settle, _store, _wire, denying_bind

pytestmark = pytest.mark.usefixtures("conversations_env")

_SENDER = "+15550002222"
_SERVED = MediaItem(kind=MediaKind.IMAGE, url="/api/interactions/media/" + "a" * 43)
_UNAVAILABLE = "This line is not available right now."
_UNSUPPORTED = "This content type is not supported here."


class _Sessions:
    """The sessions the turn reaches: each claim opens ``opened[i]``, each delivery answers or raises in turn."""

    def __init__(self, *, opened: list[Any] | None = None, delivered: list[Any] | None = None) -> None:
        self.claims: list[tuple[str, AddressClaim]] = []
        self.inputs: list[tuple[str, SessionInput, dict[str, Any] | None, str | None]] = []
        self._opened = opened or ["s-1"]
        self._delivered = delivered or [{"input_id": "in-1", "turn": None}]

    async def address_session_opened(self, agent: str, claim: AddressClaim) -> str:
        self.claims.append((agent, claim))
        answer = self._opened[min(len(self.claims), len(self._opened)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def deliver_input(
        self, session_id: str, body: SessionInput, *, reply_to: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        context = current_state_context()
        self.inputs.append((session_id, body, reply_to, None if context is None else context.door))
        answer = self._delivered[min(len(self.inputs), len(self._delivered)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _serve(monkeypatch: pytest.MonkeyPatch, sessions: _Sessions) -> _Sessions:
    monkeypatch.setattr(session_turn_module, "address_session_opened", sessions.address_session_opened)
    monkeypatch.setattr(session_turn_module, "deliver_input", sessions.deliver_input)
    return sessions


async def _accept(text: str = "hi", *, attachments: list[MediaItem] | None = None) -> str:
    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        _SENDER,
        _SENDER,
        text,
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        attachments=attachments,
    )
    await _settle()
    return message_id


async def test_an_agent_route_s_message_goes_to_its_address_s_session_as_an_input(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    sessions = _serve(monkeypatch, _Sessions())

    message_id = await _accept()

    assert sessions.claims == [
        (
            "echo",
            AddressClaim(route="line", address=_SENDER, origin=SessionOrigin(route="line", address=_SENDER)),
        )
    ]
    assert sessions.inputs == [
        ("s-1", SessionInput(text="hi"), {"route": "line", "address": _SENDER}, "channel:twilio")
    ]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.error == "delivered to session s-1 as input in-1"
    assert channel.sends == []


async def test_a_session_route_s_messages_go_to_the_session_it_names(monkeypatch):
    route = _channel_route(target_kind="session").model_copy(update={"target_name": "s-9"})
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    sessions = _serve(monkeypatch, _Sessions())

    await _accept()

    assert sessions.claims == []
    assert [(session_id, reply_to) for session_id, _, reply_to, _ in sessions.inputs] == [
        ("s-9", {"route": "line", "address": _SENDER})
    ]


async def test_a_served_attachment_rides_the_input_by_its_media_id(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    sessions = _serve(monkeypatch, _Sessions())

    await _accept("see", attachments=[_SERVED])

    assert sessions.inputs[0][1] == SessionInput(text="see", attachments=["a" * 43])


async def test_an_attachment_no_medium_serves_is_refused_for_its_content(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    sessions = _serve(monkeypatch, _Sessions())

    message_id = await _accept("see", attachments=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")])

    assert sessions.inputs == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert [sent.message for sent in channel.sends] == [_UNSUPPORTED]


@pytest.mark.parametrize(
    ("refusal", "line"),
    [
        pytest.param(BadRequestError("empty input"), _UNSUPPORTED, id="empty"),
        pytest.param(BadRequestError("kind neutral accepts no images"), _UNSUPPORTED, id="images"),
        pytest.param(NotFoundError("session s-1 is not yours or does not exist"), _UNAVAILABLE, id="not-yours"),
    ],
)
async def test_a_delivery_refused_answers_from_the_catalogue_and_records_its_cause(monkeypatch, refusal, line):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    _serve(monkeypatch, _Sessions(delivered=[refusal]))

    message_id = await _accept()

    record = await _store().get_record(message_id)
    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"input refused: {refusal}")
    assert [sent.message for sent in channel.sends] == [line]


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(LimitReachedError("you have 1 open sessions; the limit is 1."), id="limit"),
        pytest.param(UnavailableError("kind neutral declares no engine hosts"), id="kind"),
        pytest.param(NotFoundError("agent echo is not yours or does not exist"), id="template"),
    ],
)
async def test_a_first_message_whose_open_is_refused_answers_unavailable(monkeypatch, refusal):
    channel = FakeChannel()
    route = _channel_route(target_kind="agent", reply_texts=ReplyTexts(unavailable="Closed for now."))
    _wire(monkeypatch, FakeManager(route), channel)
    sessions = _serve(monkeypatch, _Sessions(opened=[refusal]))

    message_id = await _accept()

    assert sessions.inputs == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"session refused: {refusal}")
    assert [sent.message for sent in channel.sends] == ["Closed for now."]


async def test_an_agent_route_s_session_ended_meanwhile_is_passed_over_once(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    ended = ConflictError("session s-1 is closed")
    sessions = _serve(monkeypatch, _Sessions(opened=["s-1", "s-2"], delivered=[ended, {"input_id": "in-2", "turn": 1}]))

    message_id = await _accept()

    assert [session_id for session_id, *_ in sessions.inputs] == ["s-1", "s-2"]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error == "delivered to session s-2 as input in-2"


async def test_a_session_route_s_ended_session_answers_unavailable(monkeypatch):
    channel = FakeChannel()
    route = _channel_route(target_kind="session").model_copy(update={"target_name": "s-9"})
    _wire(monkeypatch, FakeManager(route), channel)
    sessions = _serve(monkeypatch, _Sessions(delivered=[ConflictError("session s-9 is closed")]))

    await _accept()

    assert len(sessions.inputs) == 1
    assert [sent.message for sent in channel.sends] == [_UNAVAILABLE]


async def test_a_route_whose_key_cannot_be_bound_answers_unavailable_and_delivers_nothing(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", denying_bind)
    sessions = _serve(monkeypatch, _Sessions())

    message_id = await _accept()

    assert (sessions.claims, sessions.inputs) == ([], [])
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error == "turn denied: the key carries no authority"
    assert [sent.message for sent in channel.sends] == [_UNAVAILABLE]
