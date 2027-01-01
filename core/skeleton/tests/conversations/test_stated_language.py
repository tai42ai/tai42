"""The language a run states for its conversation: how it is kept, whose conversation it is, and who reads it."""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.channels import ChannelAddressError, ChannelNotification
from tai42_contract.conversations import ReplyTexts, TargetConversationConfig
from tai42_contract.interactions import AskAnswer
from tai42_contract.locale import InvalidLocaleError
from tai42_contract.states import StateContext

from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations import language as language_module
from tai42_skeleton.conversations.language import acting_thread
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.thread_ids import person_thread_id, route_thread_id
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.interactions.asker_context import AnsweredConversation, session_asker
from tai42_skeleton.states.context import state_context
from tai42_skeleton.tools.builtin.conversation_language import state_conversation_language

from .conftest import (
    FakeChannel,
    FakeManager,
    _api_route,
    _channel_route,
    _intake_record,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    create_record,
    install_send_channel,
    person_address,
    send_records,
    serve_routes,
    standing_person,
)
from .pairing_harness import ASSISTANT_TARGET, pairing_channel_route, person_store, seed_target_config
from .run_contexts import conversation_run, conversation_turn

pytestmark = pytest.mark.usefixtures("conversations_env")

_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_THREAD = f"bridge:tool-line:{_ADDRESS}"

_TEXTS = ReplyTexts.model_validate({"error": {"es": "Algo salió mal.", "de": "Etwas ging schief."}})


# -- how it is kept ----------------------------------------------------------


async def test_the_last_statement_stands_in_its_canonical_spelling_for_the_retention(conversations_env, monkeypatch):
    serve_routes(monkeypatch)
    store = _store()
    assert await store.get_thread_locale("bridge:line:+1") is None

    assert await store.set_thread_locale("bridge:line:+1", "he") == "he"
    assert await store.set_thread_locale("bridge:line:+1", "pt-br") == "pt-BR"

    assert await store.get_thread_locale("bridge:line:+1") == "pt-BR"
    assert await store.get_thread_locale("bridge:line:+2") is None
    key = store.settings.keyspace.thread_locale_key("bridge:line:+1")
    assert conversations_env.ttl_ms[key] == store.settings.answer_retention_ttl_seconds * 1000


async def test_a_malformed_language_is_refused_and_the_last_one_stands(monkeypatch):
    serve_routes(monkeypatch)
    await _store().set_thread_locale("bridge:line:+1", "he")
    with pytest.raises(InvalidLocaleError):
        await _store().set_thread_locale("bridge:line:+1", "hebrew!")
    assert await _store().get_thread_locale("bridge:line:+1") == "he"


@pytest.mark.parametrize("deleted", ["thread", "route"])
async def test_it_is_deleted_with_its_thread(conversations_env, monkeypatch, deleted):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())
    conversations_env.seed_route("line")
    record = _intake_record("m-1", "PID1").model_copy(update={"delivery_status": DeliveryStatus.SILENT})
    await create_record(_store(), record)
    await _store().set_thread_locale(record.thread_id, "de")

    if deleted == "thread":
        await _store().drop_thread("line", record.thread_id)
    else:
        conversations_env.drop_route("line")
        await _store().drop_route_threads("line")

    assert await _store().get_thread_locale(record.thread_id) is None


# -- whose conversation it is ------------------------------------------------


def _context(thread: str | None, turn_id: str | None) -> StateContext:
    return StateContext(door="continuation", candidates=None, thread=thread, turn_id=turn_id)


@pytest.fixture(params=[False, True], ids=["unlinked", "linked-since"])
async def lead(request, conversations_env, monkeypatch) -> tuple[str, str]:
    """The message ``m-1`` on its route thread; that thread, and the one its sender's messages key to now."""
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())
    conversations_env.seed_target_config(
        TargetConversationConfig(target_kind="agent", target_name="echo", multichannel=True)
    )
    record = _intake_record("m-1", "PID1")
    await create_record(_store(), record, intake_token="tok")
    if not request.param:
        return record.thread_id, record.thread_id
    addresses = [person_address(_ADDRESS), person_address("+15550003333")]
    linked = standing_person("p-1", "line", target_name="echo").model_copy(update={"addresses": addresses})
    conversations_env.seed_person(linked)
    return record.thread_id, person_thread_id("p-1")


async def test_an_act_in_a_turn_is_in_the_thread_the_turn_s_participant_is_on_now(lead):
    carried, now = lead
    with conversation_turn(carried, _ADDRESS, "m-1"):
        assert await acting_thread() == now


async def test_an_act_of_a_resumed_run_is_in_the_thread_its_late_reply_joins(lead):
    carried, now = lead
    with conversation_run(carried, _ADDRESS):
        assert await acting_thread() == now


@pytest.mark.parametrize(("thread", "turn_id"), [(None, None), ("a-session", None)])
async def test_an_act_outside_a_conversation_states_nothing(thread, turn_id):
    with (
        state_context(_context(thread, turn_id)),
        pytest.raises(ValueError, match="this act is in no conversation"),
    ):
        await state_conversation_language("de")
    with pytest.raises(ValueError, match="this act is in no conversation"):
        await state_conversation_language("de")


class _Asker:
    """A session's asker whose turn answers ``conversation``."""

    session_id = "s-1"
    owner = "svc"

    def __init__(self, conversation: AnsweredConversation | None) -> None:
        self._conversation = conversation

    async def answered_conversation(self) -> AnsweredConversation | None:
        return self._conversation

    async def ask(self, shape: Any, **_: Any) -> AskAnswer:
        raise AssertionError("a statement asks nothing")


@pytest.mark.parametrize(
    ("route", "address", "thread_id"),
    [
        (_channel_route(target_kind="session"), _ADDRESS, f"bridge:line:{_ADDRESS}"),
        (_api_route(target_kind="agent"), "svc:alice", "bridge:chat:svc:alice"),
    ],
    ids=["channel", "api"],
)
async def test_an_act_of_a_session_is_in_the_conversation_its_turn_answers(monkeypatch, route, address, thread_id):
    _wire(monkeypatch, FakeManager(route), FakeChannel())

    with session_asker(_Asker(AnsweredConversation(route, address))), state_context(_context("s-1", None)):
        assert await state_conversation_language("de") == {"locale": "de"}

    assert await _store().get_thread_locale(thread_id) == "de"


async def test_a_session_s_turn_no_route_opened_states_nothing():
    with session_asker(_Asker(None)), pytest.raises(ValueError, match="this act is in no conversation"):
        await state_conversation_language("de")


# -- a conversation named by its address --------------------------------------


@pytest.fixture
def send_channel(monkeypatch, sink_redis):
    channel = install_send_channel(monkeypatch, FakeChannel())
    monkeypatch.setattr(language_module, "resolve_channel", lambda name: channel)
    return channel


def _hook_fire() -> StateContext:
    return StateContext(door="hooks", candidates=None, thread=None, turn_id=None)


@pytest.mark.parametrize(
    ("linked", "thread_id"),
    [(False, route_thread_id("line", _ADDRESS)), (True, person_thread_id("15550002222"))],
)
async def test_a_run_no_turn_started_states_it_where_its_notice_lands(lua_env, send_channel, linked, thread_id):
    await lua_env.manager.put_route(_channel_route())
    if linked:
        await lua_env.manager.target_configs.upsert(
            TargetConversationConfig(target_kind="agent", target_name="echo", multichannel=True)
        )
        person = standing_person("15550002222", "line", target_name="echo")
        other = person.addresses[0].model_copy(update={"channel": "other", "our_identity": "id-2", "address": "u-1"})
        await lua_env.seed_person(person.model_copy(update={"addresses": [*person.addresses, other]}))

    with state_context(_hook_fire()):
        stated = await state_conversation_language("de-ch", channel="twilio", recipient=_ADDRESS)
        await notify_user(ChannelNotification(message="hello", recipient=_ADDRESS), channel="twilio")

    assert stated == {"locale": "de-CH"}
    (record,) = await send_records(lua_env)
    assert record.thread_id == thread_id
    assert await lua_env.store.get_thread_locale(thread_id) == "de-CH"


@pytest.mark.parametrize("named", [{"channel": "twilio"}, {"recipient": _ADDRESS}])
async def test_half_an_address_is_refused(named):
    with state_context(_context(_THREAD, "m-1")), pytest.raises(ValueError, match="give both or neither"):
        await state_conversation_language("de", **named)
    assert await _store().get_thread_locale(_THREAD) is None


async def test_an_address_the_channel_refuses_is_refused(monkeypatch):
    class _Refusing(FakeChannel):
        async def resolve_address(self, recipient, sender_identity):
            raise ChannelAddressError("not on the allowlist")

    monkeypatch.setattr(language_module, "resolve_channel", lambda name: _Refusing())
    with pytest.raises(ChannelAddressError, match="not on the allowlist"):
        await state_conversation_language("de", channel="twilio", recipient=_ADDRESS)


async def test_an_address_no_route_serves_is_refused(monkeypatch, send_channel):
    _wire(monkeypatch, FakeManager(), FakeChannel())
    with pytest.raises(LookupError, match="no route of channel 'twilio'"):
        await state_conversation_language("de", channel="twilio", recipient=_ADDRESS)


# -- who reads it ------------------------------------------------------------


async def _accept(text: str, provider_message_id: str) -> str:
    message_id = await intake_module.accept(
        "twilio",
        _IDENTITY,
        _ADDRESS,
        _ADDRESS,
        text,
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    return message_id


async def test_a_run_that_states_a_language_and_then_fails_is_answered_in_it(monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_texts=_TEXTS, locale="es")
    _wire(monkeypatch, FakeManager(route), channel)
    seen: list[object] = []

    async def run(kwargs: dict) -> object:
        seen.append(kwargs["turn"]["subject"]["locale"])
        if kwargs["message"] == "one":
            assert await state_conversation_language("de-CH") == {"locale": "de-CH"}
        raise RuntimeError("no answer")

    _wire_tool(monkeypatch, run)

    await _accept("one", "PID1")
    await _accept("two", "PID2")

    assert [sent.message for sent in channel.sends] == ["Etwas ging schief.", "Etwas ging schief."]
    assert seen == ["es", "de-CH"]


async def test_the_stated_language_comes_before_the_person_s_stored_one(conversations_env, monkeypatch):
    channel = FakeChannel()
    seed_target_config(conversations_env)
    route = pairing_channel_route().model_copy(update={"reply_texts": _TEXTS, "locale": "es"})
    _wire(monkeypatch, FakeManager(route), channel)

    async def run(kwargs: dict) -> object:
        await state_conversation_language("de")
        raise RuntimeError("no answer")

    _wire_tool(monkeypatch, run)
    await _accept("one", "PID1")
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity=_IDENTITY, address=_ADDRESS
    )
    assert person is not None
    await person_store().set_locale(person.person_id, "es")
    await _accept("two", "PID2")

    assert [sent.message for sent in channel.sends] == ["Etwas ging schief.", "Etwas ging schief."]


@pytest.mark.parametrize(("fails", "reads"), [(False, 1), (True, 2)])
async def test_a_turn_reads_the_languages_once_and_once_more_for_a_failed_turn_s_line(monkeypatch, fails, reads):
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())

    async def run(kwargs: dict) -> str:
        if fails:
            raise RuntimeError("no answer")
        return "hello"

    _wire_tool(monkeypatch, run)
    read: list[str] = []
    stored = ConversationRecordStore.get_thread_locale

    async def _counted(self: ConversationRecordStore, thread_id: str) -> str | None:
        read.append(thread_id)
        return await stored(self, thread_id)

    monkeypatch.setattr(ConversationRecordStore, "get_thread_locale", _counted)

    await _accept("one", "PID1")

    assert read == [_THREAD] * reads
