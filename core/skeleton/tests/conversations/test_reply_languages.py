"""The fixed replies a conversation reads, each door drawing the route's text by the conversation's languages."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import cast

import pytest
from tai42_contract.channels import Channel
from tai42_contract.conversations import ConversationRoute, InboundRejectionReason, ReplyTexts
from tai42_contract.interactions import PARK_COMPLETION_FAILED

from tai42_skeleton.channels import inbound_rejection
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations.channel_refusal import notify_refusal
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.runs.chokepoint import delivery_fire
from tai42_skeleton.sessions.address_reply import SessionReply

from .conftest import (
    EchoTool,
    FakeChannel,
    FakeManager,
    _channel_route,
    _intake_record,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    create_record,
    person_address,
    serve_tool,
)
from .pairing_harness import TOOL_TARGET, pairing_channel_route, person_store, seed_target_config, wire_pairing

_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"

_TEXTS = ReplyTexts.model_validate(
    {
        "error": {"es": "Algo salió mal.", "it": "Qualcosa è andato storto.", "de": "Etwas ging schief."},
        "slow_down": {"es": "Más despacio.", "it": "Più piano."},
        "rejected_too_large": {"es": "Demasiado grande.", "it": "Troppo grande.", "de": "Zu groß."},
    }
)


def _worded(route: ConversationRoute) -> ConversationRoute:
    return route.model_copy(update={"reply_texts": _TEXTS, "locale": "es"})


def _message(message_id: str, locale: str, **fields: object) -> ConversationRecord:
    """A participant's message whose channel named ``locale``."""
    return _intake_record(message_id, "PID1").model_copy(update={"inbound_locale": locale, **fields})


async def _accept(text: str, provider_message_id: str, locale: str | None) -> str:
    return await intake_module.accept(
        "twilio",
        _IDENTITY,
        _ADDRESS,
        _ADDRESS,
        text,
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
        locale=locale,
    )


@pytest.mark.parametrize(("hint", "text"), [("it-IT", "Più piano."), ("fr", "Más despacio."), (None, "Más despacio.")])
async def test_a_shed_message_is_answered_in_its_own_language_and_its_record_keeps_it(
    conversations_env, monkeypatch, hint, text
):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    _wire(monkeypatch, FakeManager(_worded(_channel_route(target_kind="tool"))), FakeChannel())
    serve_tool(monkeypatch, EchoTool())

    await _accept("one", "PID1", hint)
    await _settle()
    shed = await _accept("two", "PID2", hint)
    await _settle()

    record = await _store().get_record(shed)
    assert record is not None
    assert (record.answer, record.inbound_locale) == (text, hint)


async def test_the_stated_language_comes_first_for_a_shed_message_and_a_refused_one(
    conversations_env, monkeypatch, register_channel
):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_worded(_channel_route(target_kind="tool"))), channel)
    serve_tool(monkeypatch, EchoTool())
    register_channel("twilio", channel)
    await _store().set_thread_locale(f"bridge:line:{_ADDRESS}", "it")

    await _accept("one", "PID1", "es")
    await _settle()
    await _accept("two", "PID2", "es")
    await _settle()
    await inbound_rejection.notify_inbound_rejected(
        channel_id="twilio",
        recipient=_ADDRESS,
        sender_identity=_IDENTITY,
        kind="document",
        reason=InboundRejectionReason.TOO_LARGE,
        locale="es",
    )

    assert [sent.message for sent in channel.sends][1:] == ["Più piano.", "Troppo grande."]


async def test_a_turn_left_stranded_is_ended_in_its_message_s_language(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_worded(_channel_route(target_kind="tool"))), channel)
    stranded = _message("stranded", "it-IT")
    await create_record(_store(), stranded, intake_token="dead-worker")
    key = _store().settings.keyspace.record_key("stranded")
    fields = await conversations_env.hgetall(key)
    conversations_env.seed_hash(key, fields | {"intake_claim": f"dead-worker:{time.time() - 1}"})

    await redrive_module.redrive_accepted()
    await _settle()

    assert [sent.message for sent in channel.sends] == ["Qualcosa è andato storto."]


async def test_the_could_not_deliver_notice_is_in_the_refused_reply_s_language(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_worded(_channel_route(target_kind="tool"))), channel)
    refused = _message("refused", "it")

    await notify_refusal(_store(), refused, cast(Channel, channel))

    assert [sent.message for sent in channel.sends] == ["Qualcosa è andato storto."]


async def test_a_session_s_line_answers_in_the_language_of_the_message_it_answers(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_worded(_channel_route(target_kind="session"))), channel)
    answered = _message("asked", "it-IT", delivery_status=DeliveryStatus.SILENT)
    await create_record(_store(), answered)

    for reply_id, asked in (("reply-1", "asked"), ("reply-2", None)):
        await send_session_reply(
            SessionReply(
                reply_id=reply_id,
                route_name="line",
                address=_ADDRESS,
                text=None,
                line="error",
                inbound_kind="message",
                turn_message_id=asked,
            )
        )

    assert [sent.message for sent in channel.sends] == ["Qualcosa è andato storto.", "Algo salió mal."]
    record = await _store().get_record("reply-1")
    assert record is not None
    assert record.inbound_locale == "it-IT"


async def test_a_resumed_turn_s_line_is_in_the_language_of_its_message(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_worded(_tool_channel_route())), channel)
    parked = _message(
        "parked",
        "it",
        route_name="tool-line",
        thread_id=f"bridge:tool-line:{_ADDRESS}",
        delivery_status=DeliveryStatus.SILENT,
    )
    await create_record(_store(), parked)

    with delivery_fire("done"):
        await completion_delivery_module.deliver_tool_completion(
            thread_id=parked.thread_id,
            completion_id="done",
            result={},
            status=PARK_COMPLETION_FAILED,
            route_name="tool-line",
            client_address=_ADDRESS,
            message_id="parked",
            inbound_kind="message",
            target_name="echo-tool",
        )
    await _settle()

    assert [sent.message for sent in channel.sends] == ["Qualcosa è andato storto."]
    record = await _store().get_record("done")
    assert record is not None
    assert record.inbound_locale == "it"


@pytest.mark.parametrize(
    ("stored", "hint", "text"),
    [("de-CH", "it", "Zu groß."), (None, "it", "Troppo grande."), ("fr", None, "Demasiado grande.")],
)
async def test_a_refused_message_is_answered_in_the_stored_language_of_its_person_first(
    conversations_env, monkeypatch, register_channel, stored, hint, text
):
    channel = FakeChannel()
    seed_target_config(conversations_env)
    wire_pairing(monkeypatch, FakeManager(_worded(pairing_channel_route())), channel)
    register_channel("twilio", channel)
    await person_store().ensure_provisional(
        replace(TOOL_TARGET, target_name="assistant"),
        person_address(_ADDRESS, routes=("line-a",)),
        locale=stored,
    )

    await inbound_rejection.notify_inbound_rejected(
        channel_id="twilio",
        recipient=_ADDRESS,
        sender_identity=_IDENTITY,
        kind="document",
        reason=InboundRejectionReason.TOO_LARGE,
        locale=hint,
    )

    assert [sent.message for sent in channel.sends] == [text]
