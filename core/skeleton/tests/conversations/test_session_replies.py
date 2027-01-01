"""A session's reply to an address of a route: an ``operator`` record of the address's conversation, keyed by what
it answers and driven through the route's answer delivery before the send returns."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from tai42_contract.conversations import Person, PersonAddress, ReplyTexts, channel_door
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data import current_user_of_record
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations import session_replies as session_replies_module
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.persons import PairingTarget
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.session_replies import SESSION_REPLY_PRINCIPAL, send_session_reply
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.conversations.turn.failed_turn import TURN_FAILED_EVENT_TOPIC
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions.asker_context import session_asker
from tai42_skeleton.sessions.actor import asks as asks_module
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.tools.builtin.conversation_language import state_conversation_language

from .._fakes.hooks_manager import RecordingHooksManager
from .conftest import (
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _api_route,
    _channel_route,
    _settle,
    _store,
    _wire,
    create_record,
    standing_person,
)
from .pairing_harness import person_store, seed_linked_person, seed_target_config
from .thread_records import (
    ADDRESS,
    IDENTITY,
    THREAD,
    THREAD_BASE_EPOCH,
    client_record,
    operator_record,
    seed,
    send_record,
    started_record,
)

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.holder import Holder

pytestmark = pytest.mark.usefixtures("conversations_env")


@pytest.fixture(autouse=True)
def queued(monkeypatch) -> set[str]:
    """The ids of the route's records whose inputs wait on the session's queue: none unless a case adds them."""
    ids: set[str] = set()

    async def _queued(session_id: str) -> frozenset[str]:
        return frozenset(ids)

    monkeypatch.setattr(session_replies_module, "queued_input_messages", _queued)
    return ids


def _reply(reply_id: str = "session-s1-7", **fields: object) -> SessionReply:
    """A reply of the session ``s1``: its text names it, a line names no session."""
    text = fields.pop("text", "the answer")
    return SessionReply(
        reply_id=reply_id,
        route_name="line",
        address=fields.pop("address", ADDRESS),  # type: ignore[arg-type]
        text=text,  # type: ignore[arg-type]
        inbound_kind=fields.pop("inbound_kind", "message"),  # type: ignore[arg-type]
        session_id=fields.pop("session_id", None if text is None else "s1"),  # type: ignore[arg-type]
        **fields,  # type: ignore[arg-type]
    )


async def test_a_text_is_minted_as_an_operator_record_and_delivered_from_the_route_identity(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    await send_session_reply(_reply())
    await _settle()

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert (record.origin, record.caller_principal, record.operator_send) == (
        "operator",
        SESSION_REPLY_PRINCIPAL,
        False,
    )
    assert (record.answer_status, record.answer, record.inbound_text) == ("answered", "the answer", "")
    assert (record.route_name, record.client_address, record.thread_id) == ("line", ADDRESS, THREAD)
    assert record.engine_originated is False
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [(sent.message, sent.recipient, sent.sender_identity) for sent in channel.sends] == [
        ("the answer", ADDRESS, IDENTITY)
    ]


async def test_a_reply_sent_again_finds_its_record_and_sends_nothing_more(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    await send_session_reply(_reply())
    await send_session_reply(_reply())

    assert [sent.message for sent in channel.sends] == ["the answer"]


@pytest.mark.parametrize(
    ("line", "texts", "sent"),
    [
        ("unavailable", None, "This line is not available right now."),
        ("unavailable", reply_texts_in("es", unavailable="Not now."), "Not now."),
        ("error", None, "Sorry, something went wrong handling your message. Please try again."),
        ("error", reply_texts_in("es", error="Oops."), "Oops."),
    ],
)
async def test_a_line_sends_the_route_s_catalogue_text(monkeypatch, line, texts, sent):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(reply_texts=texts, locale="es")), channel)

    await send_session_reply(_reply("session-s1-input-i1", text=None, line=line))

    record = await _store().get_record("session-s1-input-i1")
    assert record is not None
    assert (record.answer_status, record.answer) == ("error", sent)
    assert [message.message for message in channel.sends] == [sent]


@pytest.mark.parametrize("line", ["unavailable", "error"])
async def test_a_line_reaches_the_api_route_s_callback_as_an_error(monkeypatch, line):
    posted: list[dict] = []
    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: json.loads(body)),
    )
    _wire(monkeypatch, FakeManager(_api_route("line")))

    await send_session_reply(_reply("session-s1-input-i1", text=None, line=line, address="alice/user-7"))
    await _settle()

    record = await _store().get_record("session-s1-input-i1")
    assert record is not None
    [body] = posted
    assert (body["status"], body["answer"]) == ("error", record.answer)


@pytest.mark.parametrize("multichannel", [True, False])
async def test_a_reply_s_pairing_code_is_masked_on_its_record_where_the_target_is_multichannel(
    conversations_env, monkeypatch, multichannel
):
    seed_target_config(conversations_env, target_kind="agent", target_name="echo", multichannel=multichannel)
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    await send_session_reply(_reply(text="your code is LINK-ABCD1234"))

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert record.multichannel is multichannel
    assert record.answer == ("your code is LINK-********" if multichannel else "your code is LINK-ABCD1234")


async def test_an_engine_turn_s_reply_is_marked_on_its_record(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    await send_session_reply(_reply(engine_originated=True))

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert record.engine_originated is True


async def test_a_reply_to_a_route_gone_sends_nothing_and_logs(monkeypatch, caplog):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(), channel)

    with caplog.at_level(logging.ERROR):
        await send_session_reply(_reply())

    assert await _store().get_record("session-s1-7") is None
    assert channel.sends == []
    assert any("no longer exists" in record.getMessage() for record in caplog.records)


async def test_a_reply_to_a_linked_person_s_key_goes_where_the_person_last_wrote_from_on_the_route(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("line")
    now = datetime.now(UTC)
    addresses = [
        PersonAddress(door="channel:twilio", routes=["line"], our_identity=IDENTITY, address=address, linked_at=now)
        for address in ("+15550007777", "+15550008888")
    ]
    conversations_env.seed_person(
        Person(person_id="p-1", target_kind="agent", target_name="echo", created_at=now, addresses=addresses)
    )
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)
    for message_id, at, address in (("m1", 0, "+15550007777"), ("m2", 1, "+15550008888")):
        await seed(
            client_record(
                message_id,
                THREAD_BASE_EPOCH + at,
                status="silent",
                target=None,
                target_action=None,
                thread_id="bridge:@person:p-1",
                client_address=address,
            )
        )

    await send_session_reply(_reply(address="@person:p-1", engine_originated=True))

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert record.client_address == "+15550008888"
    assert [(sent.message, sent.recipient) for sent in channel.sends] == [("the answer", "+15550008888")]


async def test_a_reply_to_a_linked_person_who_wrote_nothing_on_the_route_sends_nothing_and_logs(
    conversations_env, monkeypatch, caplog
):
    conversations_env.seed_route("line")
    conversations_env.seed_person(standing_person("p-1", "line"))
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)

    with caplog.at_level(logging.ERROR):
        await send_session_reply(_reply(address="@person:p-1", engine_originated=True))

    assert await _store().get_record("session-s1-7") is None
    assert channel.sends == []
    assert any("holds no address of it" in record.getMessage() for record in caplog.records)


def test_a_reply_carries_its_text_or_a_line_exactly() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        _reply(text=None)
    with pytest.raises(ValueError, match="exactly one"):
        _reply(line="error")


async def test_a_text_of_a_turn_on_a_route_s_message_names_that_message_and_the_session(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    await send_session_reply(_reply(turn_message_id="m-1"))

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert (record.turn_message_id, record.target_kind, record.target_name, record.target_action) == (
        "m-1",
        "session",
        "s1",
        None,
    )


async def test_an_engine_turn_s_reply_names_the_session_and_no_turn(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    await send_session_reply(_reply("session-s1-9", engine_originated=True))

    record = await _store().get_record("session-s1-9")
    assert record is not None
    assert (record.turn_message_id, record.target_kind, record.target_name) == (None, "session", "s1")


async def test_a_line_names_no_session_and_no_turn(monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    await send_session_reply(_reply("session-s1-input-i1", text=None, line="error"))

    record = await _store().get_record("session-s1-input-i1")
    assert record is not None
    assert (record.turn_message_id, record.target_kind, record.target_name) == (None, None, None)


# -- the route's reply program ----------------------------------------------------------------------


def _message(message_id: str) -> ConversationRecord:
    """The route's record of a message delivered to the session ``s1``."""
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address=ADDRESS,
        our_identity=IDENTITY,
        provider_message_id=f"P-{message_id}",
        origin="client",
        inbound_text="hi",
        target_kind="session",
        target_name="s1",
        target_action="none",
        reply_pending=True,
        delivery_status=DeliveryStatus.SILENT,
        created_at=1_700_000_000.0,
        updated_at=1_700_000_000.0,
    )


def _programmed(reply_expr: str) -> FakeManager:
    """The ``line`` route of the session ``s1`` with ``reply_expr`` as its reply program."""
    route = _channel_route(target_kind="session").model_copy(
        update={"target_name": "s1", "reply_expr": TemplatedText(content=reply_expr)}
    )
    return FakeManager(route)


async def test_a_reply_program_builds_the_reply_s_parts_over_its_text_and_structured_output(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, _programmed('["\\(.text)", "n=\\(.structured.n)"]'), channel)

    await send_session_reply(_reply(structured={"n": 3}))
    await _settle()

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert (record.answer_status, record.answer) == ("answered", "the answer\n\nn=3")
    assert [sent.message for sent in channel.sends] == ["the answer", "n=3"]


async def test_a_reply_program_reads_the_account_the_reply_is_sent_for(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, _programmed('"\\(.text) by \\($current_user)"'), channel)

    with current_user_of_record("usr-alice"):
        await send_session_reply(_reply())
    await _settle()

    assert [sent.message for sent in channel.sends] == ["the answer by usr-alice"]


async def test_a_reply_program_reads_the_turn_rebuilt_from_the_route_s_record_of_the_message(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, _programmed('"\\(.text) on \\($turn.id // "no turn")"'), channel)
    await create_record(_store(), _message("m-1"))

    await send_session_reply(_reply(turn_message_id="m-1"))
    await send_session_reply(_reply("session-s1-9", engine_originated=True))
    await _settle()

    assert [sent.message for sent in channel.sends] == ["the answer on m-1", "the answer on no turn"]


async def test_a_reply_after_its_participant_s_person_was_merged_reads_the_thread_it_is_delivered_on(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("line")
    target = PairingTarget(target_kind="session", target_name="s1")
    seed_target_config(conversations_env, target_kind="session", target_name="s1")
    seed_linked_person(conversations_env, target, "p-new", ADDRESS, "+15550008888")
    seed_linked_person(conversations_env, target, "p-old", "+15550009999", age_days=1)
    channel = FakeChannel()
    reply_expr = '"\\(.text) on \\($turn.subject.thread) after \\([$turn.unseen.entries[].id] | join(","))"'
    _wire(monkeypatch, _programmed(reply_expr), channel)
    old, new = person_thread_id("p-old"), person_thread_id("p-new")
    await create_record(_store(), started_record("m-1", THREAD_BASE_EPOCH, session="s1", thread_id=new))
    await person_store().merge("p-new", "p-old")
    await create_record(
        _store(), operator_record("op", THREAD_BASE_EPOCH + 1, operator_send=True).model_copy(update={"thread_id": old})
    )

    await send_session_reply(_reply(turn_message_id="m-1"))
    await _settle()

    assert [(sent.recipient, sent.message) for sent in channel.sends] == [(ADDRESS, f"the answer on {old} after op")]
    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert (record.thread_id, record.answer_status) == (old, "answered")


async def test_a_reply_program_reads_the_session_s_own_read_of_the_thread_as_of_the_reply(
    conversations_env, monkeypatch, queued
):
    conversations_env.seed_route("line")
    channel = FakeChannel()
    _wire(
        monkeypatch,
        _programmed(
            '"lines=\\([$turn.lines[].content] | join("|")) unseen=\\([$turn.unseen.entries[].id] | join(","))"'
        ),
        channel,
    )
    for record in (
        client_record("c0", THREAD_BASE_EPOCH, status="error", target=("session", "s1"), target_action="none"),
        started_record("m-1", THREAD_BASE_EPOCH + 1, session="s1"),
        send_record("ask", THREAD_BASE_EPOCH + 2, session="s1"),
        client_record("q", THREAD_BASE_EPOCH + 3, status="silent", target=("session", "s1"), target_action="none"),
        operator_record("op", THREAD_BASE_EPOCH + 4, operator_send=True),
    ):
        await create_record(_store(), record)
    queued.add("q")

    await send_session_reply(_reply(turn_message_id="m-1"))
    await _settle()

    assert [sent.message for sent in channel.sends] == ["lines=line op unseen=op"]


async def test_a_reply_program_s_null_sends_nothing_and_its_record_names_no_turn(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, _programmed("null"), channel)

    await send_session_reply(_reply(turn_message_id="m-1"))
    await _settle()

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert (record.delivery_status, record.answer_status, record.answer) == (DeliveryStatus.SILENT, None, None)
    assert (record.turn_message_id, record.target_kind, record.target_name) == (None, "session", "s1")
    assert channel.sends == []


async def test_a_reply_program_s_failure_is_that_reply_s_failed_record_its_sender_reading_the_error_line(
    monkeypatch, caplog
):
    channel = FakeChannel()
    _wire(monkeypatch, _programmed(".text | error"), channel)

    await send_session_reply(_reply(turn_message_id="m-1"))
    await _settle()

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert record.error.startswith("reply_expr error:")
    assert record.turn_message_id == "m-1"
    assert [sent.message for sent in channel.sends] == [
        "Sorry, something went wrong handling your message. Please try again."
    ]
    assert not any("owes the participant no line" in logged.getMessage() for logged in caplog.records)


@pytest.mark.parametrize(
    "opened_by",
    [
        pytest.param({"engine_originated": True}, id="the session's engine"),
        pytest.param({"inbound_kind": "event", "turn_message_id": "e-1"}, id="an event"),
    ],
)
async def test_a_reply_program_s_failure_on_a_turn_no_participant_sent_sends_nothing_and_is_logged_with_its_record(
    monkeypatch, caplog, opened_by
):
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    channel = FakeChannel()
    _wire(monkeypatch, _programmed(".text | error"), channel)

    with caplog.at_level(logging.DEBUG):
        await send_session_reply(_reply(text="PRIVATE-zulu", **opened_by))
        await _settle()

    record = await _store().get_record("session-s1-7")
    assert record is not None
    assert channel.sends == []
    assert (record.delivery_status, record.answer_status, record.answer) == (DeliveryStatus.SILENT, "error", None)
    assert record.error is not None
    assert record.error.startswith("reply_expr error:")
    assert "PRIVATE-zulu" in record.error
    # The formatted log, tracebacks included.
    assert "PRIVATE-zulu" not in caplog.text
    mapping, unsent = [logged.getMessage() for logged in caplog.records if logged.levelno == logging.ERROR]
    assert mapping.startswith("conversations: mapping the run's result to a reply for route 'line' failed with ")
    assert mapping.endswith("; the result had shape: type=dict keys=['text'] {text: type=str len=12}")
    assert unsent == (
        "conversations: session reply session-s1-7 on route 'line' failed and owes the participant no line; nothing "
        "is sent to them and the record carries the error: reply_failed"
    )
    assert TURN_FAILED_EVENT_TOPIC not in [event.topic for event in hooks.events]


class _ReplyCosts:
    """A reply's reads of the route's record of the message ``answered`` and its reply program's jq evaluations."""

    def __init__(self, monkeypatch, answered: str) -> None:
        self.message_reads = self.evaluations = 0
        read, evaluate = ConversationRecordStore.get_record, session_replies_module.mapped_reply

        async def counted_read(this: ConversationRecordStore, message_id: str) -> ConversationRecord | None:
            if message_id == answered:
                self.message_reads += 1
            return await read(this, message_id)

        async def counted_evaluate(*args: Any, **kwargs: Any) -> Any:
            self.evaluations += 1
            return await evaluate(*args, **kwargs)

        monkeypatch.setattr(ConversationRecordStore, "get_record", counted_read)
        monkeypatch.setattr(session_replies_module, "mapped_reply", counted_evaluate)


@pytest.mark.parametrize(("reply_expr", "costs"), [(None, (1, 0)), ('"\\(.text)"', (1, 1))], ids=["none", "a program"])
async def test_a_reply_reads_the_message_s_record_once_and_a_reply_program_is_one_jq_evaluation(
    monkeypatch, reply_expr, costs
):
    manager = FakeManager(_channel_route(target_kind="session")) if reply_expr is None else _programmed(reply_expr)
    _wire(monkeypatch, manager, FakeChannel())
    await create_record(_store(), _message("m-1"))
    counted = _ReplyCosts(monkeypatch, "m-1")

    await send_session_reply(_reply(turn_message_id="m-1"))

    assert (counted.message_reads, counted.evaluations) == costs


def test_a_line_carries_no_structured_output() -> None:
    with pytest.raises(ValueError, match="carries no structured output"):
        _reply(text=None, line="error", structured={"n": 1})


async def test_an_agent_behind_an_api_route_states_the_language_its_next_line_is_sent_in(monkeypatch):
    texts = ReplyTexts.model_validate({"unavailable": {"es": "No disponible.", "de": "Nicht verfügbar."}})
    route = _api_route(target_kind="agent", reply_texts=texts, locale="es")
    manager = FakeManager(route.model_copy(update={"callback_url": None, "callback_secret": None}))
    _wire(monkeypatch, manager, FakeChannel())
    monkeypatch.setattr(asks_module, "get_conversations_manager", lambda: manager)

    async def input_of_turn(session_id: str, turn: int) -> Any:
        reply_to = {"route": "chat", "address": "svc:alice", "message_id": "m-1", "inbound_kind": "message"}
        return SimpleNamespace(input_id="i-1", reply_to=reply_to)

    monkeypatch.setattr(asks_module, "input_of_turn", input_of_turn)
    held = SimpleNamespace(session_id="s1", record=SimpleNamespace(origin=None, owner="svc"))
    asker = asks_module.CallAsker(cast("Holder", SimpleNamespace(held=held)), turn=1, work_id=None, call_id="c-1")

    with session_asker(asker):
        await state_conversation_language("de")
    await send_session_reply(
        SessionReply(
            reply_id="r-1",
            route_name="chat",
            address="svc:alice",
            text=None,
            inbound_kind="message",
            line="unavailable",
        )
    )

    record = await _store().get_record("r-1")
    assert record is not None
    assert (record.thread_id, record.answer) == ("bridge:chat:svc:alice", "Nicht verfügbar.")
