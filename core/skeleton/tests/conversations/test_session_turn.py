"""A session-kind route's turn: the message delivered as an input of its session, or refused from the catalogue.

An ``agent`` target's address goes to the session the session map gives its key (a linked person's addresses
to one), a ``session`` target's every address to the one session it names; the input carries the route's door and
key and the route and the sender's address as its ``reply_to``. A message no session took is the route's failed turn
of the address: ``rejected_unsupported_type`` for its content, ``unavailable`` for every other refusal. A message a
session holds as its input is the session's turn, whatever fails after the input's write — live or on a re-drive.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from tai42_contract.errors import UnavailableError
from tai42_contract.interactions import MediaItem, MediaKind
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.sessions import SessionInput
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.session_taken import _input_id
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.interactions.media_claims import media_refusal
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, LimitReachedError, NotFoundError
from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.operations.sessions.input_seam import InputDoorNotHeldError
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.sessions.input_content import InputContentRefusedError

from .conftest import FakeChannel, FakeManager, _channel_route, _settle, _store, _wire, denying_bind
from .session_delivery import SENDER, FakeSessions, accept_message, every_target_stands, serve_sessions

pytestmark = pytest.mark.usefixtures("conversations_env")

_SERVED = MediaItem(kind=MediaKind.IMAGE, url="/api/interactions/media/" + "a" * 43)
_UNAVAILABLE = "This line is not available right now."
_UNSUPPORTED = "This content type is not supported here."


async def test_an_agent_route_s_message_goes_to_its_address_s_session_as_an_input(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    sessions = serve_sessions(monkeypatch, FakeSessions())

    message_id = await accept_message()

    assert sessions.claims == [
        (
            "echo",
            RecordKeyClaim(kind="route", name="line", key=SENDER),
        )
    ]
    assert sessions.inputs == [
        (
            "s-1",
            SessionInput(text="hi"),
            {"route": "line", "address": SENDER, "message_id": message_id, "inbound_kind": "message"},
            "channel:twilio",
        )
    ]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.error == "delivered to session s-1 as input in-1"
    assert (record.target_action, record.target_kind, record.target_name) == ("none", "session", "s-1")
    assert (record.reply_pending, record.unseen_pending) == (True, None)
    assert channel.sends == []


async def test_the_route_s_own_working_sign_ends_before_the_session_is_handed_the_message(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    sessions = serve_sessions(monkeypatch, FakeSessions())
    acts: list[str] = []
    deliver = sessions.deliver_input

    async def delivering(*args: Any, **kwargs: Any) -> dict[str, Any]:
        acts.append("delivered")
        return await deliver(*args, **kwargs)

    monkeypatch.setattr(hand_over_module, "deliver_input", delivering)
    monkeypatch.setattr(working_signal, "start_turn", lambda record, route: acts.append(f"started {record.message_id}"))
    monkeypatch.setattr(working_signal, "stop", lambda run_id: acts.append(f"stopped {run_id}"))

    message_id = await accept_message()

    assert acts[:3] == [f"started {message_id}", f"stopped {message_id}", "delivered"]


async def test_a_session_route_s_messages_go_to_the_session_it_names(monkeypatch):
    route = _channel_route(target_kind="session").model_copy(update={"target_name": "s-9"})
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    sessions = serve_sessions(monkeypatch, FakeSessions())

    message_id = await accept_message()

    assert sessions.claims == []
    assert [(session_id, reply_to) for session_id, _, reply_to, _ in sessions.inputs] == [
        ("s-9", {"route": "line", "address": SENDER, "message_id": message_id, "inbound_kind": "message"})
    ]


async def test_a_served_attachment_rides_the_input_by_its_media_id(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    sessions = serve_sessions(monkeypatch, FakeSessions())

    await accept_message("see", attachments=[_SERVED])

    assert sessions.inputs[0][1] == SessionInput(text="see", attachments=["a" * 43])


async def test_an_attachment_no_medium_serves_is_refused_for_its_content(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    sessions = serve_sessions(monkeypatch, FakeSessions())

    message_id = await accept_message(
        "see", attachments=[MediaItem(kind=MediaKind.IMAGE, url="https://cdn.example/i.png")]
    )

    assert sessions.inputs == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == "input refused: attachment 'https://cdn.example/i.png' is no medium the platform serves"
    assert [sent.message for sent in channel.sends] == [_UNSUPPORTED]


@pytest.mark.parametrize(
    ("refusal", "line"),
    [
        pytest.param(InputContentRefusedError("empty input"), _UNSUPPORTED, id="empty"),
        pytest.param(InputContentRefusedError("kind neutral accepts no images"), _UNSUPPORTED, id="images"),
        pytest.param(media_refusal("m-1"), _UNSUPPORTED, id="media"),
        pytest.param(NotFoundError("session s-1 is not yours or does not exist"), _UNAVAILABLE, id="not-yours"),
    ],
)
async def test_a_delivery_refused_answers_from_the_catalogue_and_records_its_cause(monkeypatch, refusal, line):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    serve_sessions(monkeypatch, FakeSessions(delivered=[refusal]))

    message_id = await accept_message()

    record = await _store().get_record(message_id)
    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"input refused: {refusal}")
    assert record.target_action == "none"
    assert [sent.message for sent in channel.sends] == [line]


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(LimitReachedError("you have 1 open sessions; the limit is 1."), id="limit"),
        pytest.param(UnavailableError("kind neutral declares no engine hosts"), id="kind"),
        pytest.param(NotFoundError("agent echo is not yours or does not exist"), id="template"),
        pytest.param(BadRequestError("kind neutral is not registered"), id="unregistered-kind"),
    ],
)
async def test_a_first_message_whose_open_is_refused_answers_unavailable(monkeypatch, refusal):
    channel = FakeChannel()
    route = _channel_route(
        target_kind="agent", reply_texts=reply_texts_in("es", unavailable="Closed for now."), locale="es"
    )
    _wire(monkeypatch, FakeManager(route), channel)
    sessions = serve_sessions(monkeypatch, FakeSessions(opened=[refusal]))

    message_id = await accept_message()

    assert sessions.inputs == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"input refused: {refusal}")
    assert [sent.message for sent in channel.sends] == ["Closed for now."]


async def test_a_message_at_a_route_whose_agent_was_deleted_answers_unavailable_and_records_the_words(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    gone = HeldNameGoneError("agent echo does not exist (deleted)")
    sessions = serve_sessions(monkeypatch, FakeSessions(target_gone=gone))

    message_id = await accept_message()

    assert (sessions.claims, sessions.inputs) == ([], [])
    record = await _store().get_record(message_id)
    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"input refused: {gone}")
    assert [sent.message for sent in channel.sends] == [_UNAVAILABLE]


async def test_an_agent_route_s_session_ended_meanwhile_is_passed_over_once(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), FakeChannel())
    ended = ConflictError("session s-1 is closed")
    sessions = serve_sessions(
        monkeypatch, FakeSessions(opened=["s-1", "s-2"], delivered=[ended, {"input_id": "in-2", "turn": 1}])
    )

    message_id = await accept_message()

    assert [session_id for session_id, *_ in sessions.inputs] == ["s-1", "s-2"]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error == "delivered to session s-2 as input in-2"


async def test_a_session_route_s_ended_session_answers_unavailable(monkeypatch):
    channel = FakeChannel()
    route = _channel_route(target_kind="session").model_copy(update={"target_name": "s-9"})
    _wire(monkeypatch, FakeManager(route), channel)
    sessions = serve_sessions(monkeypatch, FakeSessions(delivered=[ConflictError("session s-9 is closed")]))

    await accept_message()

    assert len(sessions.inputs) == 1
    assert [sent.message for sent in channel.sends] == [_UNAVAILABLE]


async def test_a_route_whose_key_cannot_be_bound_answers_unavailable_and_delivers_nothing(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="agent")), channel)
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", denying_bind)
    sessions = serve_sessions(monkeypatch, FakeSessions())

    message_id = await accept_message()

    assert (sessions.claims, sessions.inputs) == ([], [])
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error == "turn denied: the key carries no authority"
    assert [sent.message for sent in channel.sends] == [_UNAVAILABLE]


def _committed_then(monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> dict[str, str]:
    """The input seam writes each input as committed — kept by id, its session's — then its hold's try raises."""
    held: dict[str, str] = {}

    async def reached(session_id: str, *, delivering: bool = False) -> Any:
        return None

    @asynccontextmanager
    async def claimed(record: Any, input_id: str, media: Any, *, principal: str) -> AsyncIterator[None]:
        yield

    async def written(
        session_id: str,
        input_id: str,
        body: SessionInput,
        door: str,
        reply_to: dict[str, Any] | None,
        **shaping: object,
    ) -> tuple[int, dict[str, Any], asyncio.Future[int | None]]:
        held[input_id] = session_id
        return 1, {}, asyncio.get_running_loop().create_future()

    async def hold_tried(session_id: str) -> None:
        raise failure

    async def unheld(input_id: str) -> None:
        return None

    async def turn_ended(session_id: str, input_id: str) -> None:
        return None

    monkeypatch.setattr(input_seam, "lookup_door", lambda name: None)
    monkeypatch.setattr(input_seam, "reached_session", reached)
    monkeypatch.setattr(input_seam, "ended_detail", lambda record, now: None)
    monkeypatch.setattr(input_seam, "claimed_input_media", claimed)
    monkeypatch.setattr(input_seam, "_write_input", written)
    monkeypatch.setattr(input_seam, "hold_and_serve", hold_tried)
    every_target_stands(monkeypatch)
    monkeypatch.setattr(hand_over_module, "find_input", unheld)
    monkeypatch.setattr(session_turn_module, "until_input_ended", turn_ended)
    return held


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(InputDoorNotHeldError("api:sessions"), id="internal-operation-error"),
        pytest.param(NotFoundError("agent echo is not yours or does not exist"), id="refusing-operation-error"),
        pytest.param(ConnectionError("the database went away"), id="other-error"),
    ],
)
async def test_a_failure_after_the_input_s_write_leaves_the_turn_the_session_s(monkeypatch, caplog, failure):
    channel = FakeChannel()
    route = _channel_route(target_kind="session").model_copy(update={"target_name": "s-9"})
    _wire(monkeypatch, FakeManager(route), channel)
    held = _committed_then(monkeypatch, failure)

    message_id = await accept_message()

    ((input_id, session_id),) = held.items()
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.error == f"delivered to session s-9 as input {input_id}"
    assert session_id == "s-9"
    assert channel.sends == []
    (logged,) = [entry for entry in caplog.records if entry.levelno == logging.ERROR and entry.exc_info]
    assert logged.getMessage() == f"sessions: session s-9 holds input {input_id}; a step after its write failed"
    assert logged.exc_info[1] is failure


async def _stranded_after_its_input_s_write(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeManager, FakeChannel, str]:
    """A session route's message whose input committed, its turn lost before its outcome: the record at intake."""
    channel = FakeChannel()
    route = _channel_route(target_kind="session").model_copy(update={"target_name": "s-9"})
    manager = FakeManager(route)
    _wire(monkeypatch, manager, channel)
    sessions = serve_sessions(monkeypatch, FakeSessions(delivered=[asyncio.CancelledError()]))
    delivered = sessions.deliver_input

    async def committed_then_lost(session_id: str, body: SessionInput, **seam: Any) -> dict[str, Any]:
        sessions.held[seam["input_id"]] = session_id
        return await delivered(session_id, body, **seam)

    monkeypatch.setattr(hand_over_module, "deliver_input", committed_then_lost)

    message_id = await accept_message()
    stranded = await _store().get_record(message_id)
    assert stranded is not None
    assert stranded.delivery_status is DeliveryStatus.ACCEPTED
    return manager, channel, message_id


class _RouteStoreDownError(ConnectionError):
    """The route store's failure on the lookup of the route whose retention keeps the ended record."""


@pytest.mark.parametrize("lookup", ["present", "gone", "failed-once"])
async def test_a_record_stranded_after_its_input_s_write_is_re_driven_as_the_session_s_turn_whatever_its_route(
    monkeypatch, lookup
):
    manager, channel, message_id = await _stranded_after_its_input_s_write(monkeypatch)
    if lookup == "gone":
        await manager.delete_route("line")
    if lookup == "failed-once":

        async def get_route(route_name: str) -> None:
            raise _RouteStoreDownError("the route store went away")

        with monkeypatch.context() as down:
            down.setattr(manager, "get_route", get_route)
            with pytest.raises(_RouteStoreDownError):
                await redrive_module._resolve_stranded_intake(message_id)
        # The record stays at intake, for the next re-drive.
        stranded = await _store().get_record(message_id)
        assert stranded is not None
        assert stranded.delivery_status is DeliveryStatus.ACCEPTED

    await redrive_module._resolve_stranded_intake(message_id)
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.error == f"delivered to session s-9 as input {_input_id(record)}"
    assert (record.target_action, record.target_kind, record.target_name) == ("none", "session", "s-9")
    assert record.reply_pending is True
    assert channel.sends == []
