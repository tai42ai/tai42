"""The tool-target turn: payload/reply mapping, silent and error outcomes, and api-door silent delivery."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.access_control import acting_principal
from tai42_contract.conversations import ROUTE_KIND, AnswerPart, ConversationRoute, OverlapPolicy
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_contract.media_formats import ConversionLine, MediaConversionRecord
from tai42_contract.template import TemplatedText
from tai42_contract.tools import RetryLevel
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils import render as door_contract_module
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.app.media_claiming_kinds import file_names_result
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.media_meta import CONVERSION_MEDIA_KIND
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import route_reply as route_reply_module
from tai42_skeleton.conversations.turn import target as target_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module
from tai42_skeleton.conversations.turn.unseen import MemoryLine, ThreadUnseen
from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.interactions import media_ingest
from tai42_skeleton.interactions.media_claims import ClaimingKind, register_claiming_kind
from tai42_skeleton.media_formats import convert
from tai42_skeleton.media_formats.convert import ConvertingPlace
from tai42_skeleton.media_formats.store import DefaultConversions
from tai42_skeleton.tools.binding.errors import UnreachedToolError

from .._fakes.caller_identity import caller_identity, executing_as
from .._fakes.ownership_check import admit_every_use
from .._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..operations.model_call._rig import on_the_platform
from .conftest import (
    NO_REPLY_WINDOW,
    NO_UNSEEN,
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _FakeTemplateApp,
    _FakeTools,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    denying_bind,
    media_blob,
)
from .fetched_media import Uploads, media_id, uploads_of
from .thread_records import ADDRESS, IDENTITY, THREAD, THREAD_BASE_EPOCH, client_record, operator_record


async def test_tool_target_delivers_its_string_reply(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    tools = _wire_tool(monkeypatch, lambda kw: f"tool saw {kw['message']} from {kw['sender']}")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        " +15550002222 ",
        " +15550002222 ",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # The default kwargs are {message, sender, our_identity, channel, route, turn} — canonical
    # address for the sender, the line (channel identity) and route the turn arrived on, and the
    # generic turn block naming this channel message — and the sync tool is offloaded off
    # the event loop.
    assert tools.calls == [
        {
            "key": "echo-tool",
            "arguments": {
                "message": "hi",
                "sender": "+15550002222",
                "our_identity": "+15550001111",
                "channel": "twilio",
                "route": "tool-line",
                "turn": {
                    "id": message_id,
                    "inbound": {"id": "PID1", "kind": "message", "source": "twilio"},
                    "address": "+15550002222",
                    "subject": {
                        "target_kind": "tool",
                        "target_name": "echo-tool",
                        "person": None,
                        "thread": "bridge:tool-line:+15550002222",
                        "locale": None,
                    },
                    "reply_window": {"state": "none", "closes_at": None},
                    "unseen": {"truncated": False, "entries": []},
                    "lines": [],
                },
            },
            "offload_sync": True,
        }
    ]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "answered"
    assert record.answer == "tool saw hi from +15550002222"
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert [n.message for n in channel.sends] == ["tool saw hi from +15550002222"]


@pytest.mark.parametrize("reply", [None, "", "   "])
async def test_tool_target_none_or_blank_reply_is_silent(conversations_env, monkeypatch, reply):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: reply)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    # Terminal SILENT: no answer, no answer_status, nothing sent — by design, not an error.
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer is None
    assert record.answer_status is None
    assert channel.sends == []


async def test_tool_target_start_expr_maps_the_kwargs(conversations_env, monkeypatch):
    # A preset-shaped payload: an expr emitting {"example_config_kwargs": {...}}.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{example_config_kwargs: {text: .message, from: .sender}}")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "run it",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"example_config_kwargs": {"text": "run it", "from": "+15550002222"}}


@pytest.mark.parametrize("level", list(RetryLevel))
async def test_a_tool_target_runs_at_its_route_s_retry_choice(conversations_env, monkeypatch, level):
    route = _tool_channel_route().model_copy(update={"retry": level})
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "run it",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.retries == [level]


def _asks_record(route):
    return record_module._new_record(
        route=route,
        message_id="m-ev",
        thread_id="bridge:tool-line:+15550002222",
        client_address="+15550002222",
        caller_principal=None,
        provider_message_id="PID1",
        inbound_text="hi",
        delivery_status=DeliveryStatus.ACCEPTED,
    )


async def test_a_tool_caller_ask_with_no_reply_or_resume_parks_nowhere(conversations_env, monkeypatch):
    # A composed tool that caller-asks under a tool route
    # with NO reply/resume. What the tool turn does with that caller-ask: the
    # ask surfaces as an ``asks`` outcome and, with no ``reply_expr``, is dropped SILENTLY — the
    # question never reaches the user. With no ``resume_expr`` the door has no path to resume the
    # parked run either, and the completion-delivery path carries the run's TERMINAL (which never
    # arrives while the caller-ask is unanswered), not the caller-ask's answer. So the caller-ask
    # parks NOWHERE — the SAME defect the asking-model-call create rule addresses, reached at run time.
    from tai42_contract.interactions import ParkedEntry, VisitOutcome

    route = _tool_channel_route()  # no reply_expr, no resume_expr
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "unused")

    async def _asks(**kwargs):
        return VisitOutcome(action="started", kind="asks", asks=[ParkedEntry(id="i-1", status="asking", to="caller")])

    monkeypatch.setattr(hand_over_module, "visit", _asks)

    record = _asks_record(route)
    outcome, _ = await tool_turn_module._run_tool_turn(
        route,
        "hi",
        "bridge:tool-line:+15550002222",
        "+15550002222",
        record=record,
        locales=(),
        batch=overlap_module.Batch(lead=record, members=[record]),
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )
    # The caller-ask is dropped silently — it parks nowhere.
    assert isinstance(outcome, outcome_module._SilentOutcome)


async def test_a_tool_caller_ask_with_reply_and_resume_lands(conversations_env, monkeypatch):
    # The counterpart: WITH both exprs the same caller-ask lands — its entries map through
    # ``reply_expr`` to a delivered question, so landing is exactly reply_expr + resume_expr.
    from tai42_contract.interactions import ParkedEntry, VisitOutcome

    route = _tool_channel_route(reply_expr='"please decide: " + ($asks[0].id)', start_expr=".")
    # resume_expr lives on the route directly (ParkableDoorMixin); build it through the model.
    route = route.model_copy(update={"resume_expr": TemplatedText(content="$parked[0].id")})
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "unused")

    async def _asks(**kwargs):
        return VisitOutcome(action="started", kind="asks", asks=[ParkedEntry(id="i-1", status="asking", to="caller")])

    monkeypatch.setattr(hand_over_module, "visit", _asks)

    record = _asks_record(route)
    outcome, _ = await tool_turn_module._run_tool_turn(
        route,
        "hi",
        "bridge:tool-line:+15550002222",
        "+15550002222",
        record=record,
        locales=(),
        batch=overlap_module.Batch(lead=record, members=[record]),
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )
    assert isinstance(outcome, outcome_module._ResolvedOutcome)


async def test_tool_target_parked_bound_as_jq_has_no_null_keys(conversations_env, monkeypatch):
    # A parked entry's unset optional fields are ABSENT from ``$parked``, never null-valued keys:
    # the door binds the one compact shape.
    from tai42_contract.interactions import ParkedEntry

    channel = FakeChannel()
    route = _tool_channel_route(
        start_expr="{parked_nulls: [$parked[0] | to_entries[] | select(.value == null) | .key]}"
    )
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    async def _one():
        return [ParkedEntry(id="i-1", status="asking")]

    monkeypatch.setattr(tool_turn_module, "list_parked", _one)

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "run it",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"parked_nulls": []}


async def test_tool_target_kwargs_carry_the_turn_thread_id(conversations_env, monkeypatch):
    # Composed accept→turn→dispatch: the routed tool's received kwargs carry the thread_id
    # matching the thread this turn ran under — the same opaque id the thread doors address.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{tid: .thread_id}")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "run it",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    expected_thread = route_thread_id("tool-line", "+15550002222")
    assert tools.calls[0]["arguments"] == {"tid": expected_thread}
    # The kwargs' thread_id is the very thread the turn's record was written under — the id
    # the thread doors accept (``DELETE .../thread?thread_id=``).
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.thread_id == expected_thread


async def test_tool_target_reply_expr_over_an_envelope_dict(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"result": {"reply": "from the envelope"}})

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == "from the envelope"
    assert [n.message for n in channel.sends] == ["from the envelope"]


async def test_tool_target_reply_expr_yielding_null_is_silent(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"result": {}})  # .reply // null -> null

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []


async def test_tool_target_success_status_maps_through_reply_expr(conversations_env, monkeypatch):
    # The success terminal is the mapped one — unchanged.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"status": "success", "result": {"reply": "all done"}})

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "answered"
    assert [n.message for n in channel.sends] == ["all done"]


@pytest.mark.parametrize(
    "result",
    [
        # No status key at all — the arbitrary dict most tools return.
        {"result": {"reply": "all done"}},
        # A RETURNED value is a SUCCESS: the turn does no status inspection, so a ``status`` key of
        # ANY value is a plain payload field that keeps mapping — a tool's own vocabulary, a status
        # report about a run, the park-completion FIRE vocabulary, or an engine terminal name alike.
        {"status": "queued", "result": {"reply": "all done"}},
        {"status": "not_found", "result": {"reply": "all done"}},
        {"status": "errored", "result": {"reply": "all done"}},
        {"status": "failed", "result": {"reply": "all done"}},
        {"status": "aborted", "result": {"reply": "all done"}},
        {"status": "suspended", "result": {"reply": "all done"}},
        # A null / non-string status is a plain payload field like any other.
        {"status": None, "result": {"reply": "all done"}},
        {"status": 500, "result": {"reply": "all done"}},
        {"status": ["error"], "result": {"reply": "all done"}},
    ],
)
async def test_a_returned_value_maps_through_reply_expr_regardless_of_any_status_key(
    conversations_env, monkeypatch, result
):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: result)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "answered"
    assert [n.message for n in channel.sends] == ["all done"]


async def test_tool_target_suspended_interaction_ends_the_turn_silently(conversations_env, monkeypatch):
    # A tool that async-parks the caller returns the generic SuspendedInteraction
    # sentinel; the turn recognizes it by TYPE (never a reply_expr mapping) and ends
    # silently with its reply pending — the parked continuation's answer is the turn's reply.
    from tai42_contract.interactions import SuspendedInteraction

    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: SuspendedInteraction(interaction_id="i-async"))

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer is None
    assert record.answer_status is None
    assert record.reply_pending is True
    assert channel.sends == []


async def test_tool_target_wrong_typed_result_is_an_error(conversations_env, monkeypatch):
    # No reply_expr, so a non-null/non-string result is a turn error, not a silent drop.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: {"unexpected": "dict"})

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert [n.message for n in channel.sends] == [built_in_text("error")]


@pytest.mark.parametrize(
    ("result", "fault"),
    [
        (["hello", {"type": "image", "data": "eA==", "mimeType": "image/png"}], "element 1 is not a message part"),
        (["hello", 7], "element 1 is not a message part"),
        ([" "], "element 0 is a blank string"),
        ([], "the list is empty"),
        ({"unexpected": "dict"}, "it is of type dict, not null, a string or a list of message parts"),
    ],
    ids=["an image", "a number", "a blank", "an empty list", "a mapping"],
)
async def test_a_result_that_is_no_reply_on_a_route_with_no_reply_expr_says_what_to_set(
    conversations_env, monkeypatch, result, fault
):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: result)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error == (
        f"the tool's result is not a reply: {fault}; set a reply_expr on the route that builds the reply"
    )
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_tool_target_that_raises_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)

    def _boom(kw):
        raise RuntimeError("tool blew up")

    _wire_tool(monkeypatch, _boom)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert "tool blew up" in record.error
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_a_channel_tool_error_uses_the_route_reply_texts_error_when_set(conversations_env, monkeypatch):
    # A route carrying ``reply_texts.error`` sends THAT participant-facing reply on a failed turn,
    # while the record's internal ``error`` detail keeps the diagnosable wording unchanged.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=spanish), locale="es")),
        channel,
    )

    def _boom(kw):
        raise RuntimeError("tool blew up")

    _wire_tool(monkeypatch, _boom)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    # The participant sees the route's custom reply, not the built-in default.
    assert record.answer == spanish
    assert [n.message for n in channel.sends] == [spanish]
    # The internal detail is untouched — only the participant-facing answer resolves through the route.
    assert record.error is not None
    assert "tool blew up" in record.error


async def test_a_channel_tool_error_falls_back_to_the_default_when_unset(conversations_env, monkeypatch):
    # With no ``reply_texts.error`` the same failure delivers the built-in default reply.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)

    def _boom(kw):
        raise RuntimeError("tool blew up")

    _wire_tool(monkeypatch, _boom)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == built_in_text("error")
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_tool_target_start_expr_multi_emit_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".message, .sender")  # two emits
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "unreachable")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls == []  # the tool never ran
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_a_door_program_s_failure_is_logged_with_no_word_of_the_message(conversations_env, monkeypatch, caplog):
    route = _tool_channel_route(start_expr=".message | tonumber")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "unreachable")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "my secret words",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error is not None
    failure_class = record.error.removeprefix("door contract error (").removesuffix(")")
    [logged] = [entry for entry in caplog.records if "door contract" in entry.getMessage()]
    assert (logged.levelname, logged.exc_info) == ("ERROR", None)
    assert repr(route.route_name) in logged.getMessage()
    assert failure_class in logged.getMessage()
    assert "secret words" not in caplog.text


async def test_tool_target_start_expr_non_object_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".message")  # emits a string, not an object
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "unreachable")

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls == []  # the mapping failed before the tool ran
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_tool_target_reply_expr_multi_emit_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".a, .b")  # two emits
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"a": "one", "b": "two"})

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_tool_target_reply_expr_non_string_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".count")  # emits a number
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"count": 42})

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == "reply_expr error: reply_expr must emit null, a string, or an array of parts, emitted int"
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_tool_target_denied_bind_is_an_error_answered_unavailable(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "unreachable")

    monkeypatch.setattr(route_identity_module, "bind_execution_identity", denying_bind)

    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)

    message_id = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error is not None
    assert "denied" in record.error
    assert [n.message for n in channel.sends] == [built_in_text("unavailable")]


async def test_tool_target_dispatch_is_offloaded_off_the_event_loop(conversations_env, monkeypatch):
    # A synchronous tool must run off the loop, or a blocking dispatch starves the turn
    # engine; the bridge always dispatches with offload_sync set.
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls[0]["offload_sync"] is True


async def test_tool_target_start_expr_reads_our_identity_and_channel(conversations_env, monkeypatch):
    # our_identity and channel reach the tool through start_expr; on the channel door they
    # carry the route's real values.
    channel = FakeChannel()
    route = _tool_channel_route(start_expr="{oid: .our_identity, ch: .channel}")
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"oid": "+15550001111", "ch": "twilio"}


async def test_tool_target_start_expr_our_identity_and_channel_are_null_on_the_api_door(conversations_env, monkeypatch):
    # An api route carries no channel/our_identity, so both read as null through start_expr.
    route = _tool_api_route(start_expr="{oid: .our_identity, ch: .channel}")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    await api_door_module.submit_api_message(
        "tool-api", "user-7", "hi", "alice", wait_seconds=5, client_connected=_connected
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"oid": None, "ch": None}


async def test_tool_target_start_expr_reads_the_route_name(conversations_env, monkeypatch):
    # The name of the route the turn entered through reaches the tool through start_expr, so a tool
    # bound to several routes can tell them apart.
    route = _tool_channel_route(route_name="line-a", start_expr="{r: .route}")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"r": "line-a"}


async def test_tool_target_start_expr_reads_the_route_name_on_the_api_door(conversations_env, monkeypatch):
    # On the api door the route name is honest too — never null — so the same start_expr works there.
    route = _tool_api_route(route_name="chat-a", start_expr="{r: .route}")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    await api_door_module.submit_api_message(
        "chat-a", "user-7", "hi", "alice", wait_seconds=5, client_connected=_connected
    )
    await _settle()

    assert tools.calls[0]["arguments"] == {"r": "chat-a"}


async def test_tool_target_default_kwargs_on_the_api_door_null_line_honest_route(conversations_env, monkeypatch):
    # A no-start_expr tool route on the api door dispatches the default kwargs: the api door carries
    # no line, so our_identity and channel are null, while the route name is honest (never null).
    route = _tool_api_route(route_name="chat-a")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    await api_door_module.submit_api_message(
        "chat-a", "user-7", "hi", "alice", wait_seconds=5, client_connected=_connected
    )
    await _settle()

    kwargs = tools.calls[0]["arguments"]
    assert kwargs["message"] == "hi"
    assert kwargs["our_identity"] is None
    assert kwargs["channel"] is None
    assert kwargs["route"] == "chat-a"


async def test_tool_target_over_the_api_door_silent_delivers_a_signed_silent_callback(conversations_env, monkeypatch):
    # A silent api-door tool turn keeps its 202 promise through a signed callback carrying
    # the explicit silent marker and NO answer field.
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, lambda kw: None)
    posted: list = []

    monkeypatch.setattr(
        delivery_api_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: (url, signature, json.loads(body))),
    )

    result = await api_door_module.submit_api_message(
        "tool-api", "user-7", "hi", "alice", wait_seconds=0, client_connected=_connected
    )
    assert result.answer is None  # 202: the outcome is delivered out of band
    await _settle()

    assert len(posted) == 1  # exactly one callback, no double-fire
    url, signature, body = posted[0]
    assert url == "https://cb.example/x"
    assert signature.startswith("sha256=")
    assert body == {"message_id": result.message_id, "thread_id": result.thread_id, "status": "silent"}
    assert "answer" not in body
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.answer_status == "silent"
    assert record.answer is None
    assert record.delivery_status is DeliveryStatus.DELIVERED


async def test_tool_target_over_the_api_door_silent_sync_wait_returns_the_marker(conversations_env, monkeypatch):
    # A silent turn finishing inside the sync wait returns the silent marker inline (200)
    # with its callback suppressed, exactly as an answered turn is.
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, lambda kw: None)
    posted: list = []
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback(posted))

    result = await api_door_module.submit_api_message(
        "tool-api", "user-7", "hi", "alice", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()

    assert result.answer is not None
    assert result.answer.status == "silent"
    assert result.answer.answer is None
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert posted == []  # the sync wait delivered it; no callback fired


async def test_tool_turn_deposits_the_route_state_binding_on_the_ambient_invocation(
    conversations_env, monkeypatch
) -> None:
    # The real ``_run_tool_turn`` seam reads the target config's binding and deposits it on the
    # ambient ToolInvocation around the tool dispatch, so the chokepoint carries it forward.
    from tai42_contract.conversations import TargetConversationConfig
    from tai42_contract.states import StateAttach, StateBinding
    from tai42_contract.tools import current_tool_invocation

    binding = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".thread_id"))])
    conversations_env.seed_target_config(
        TargetConversationConfig(target_kind="tool", target_name="echo-tool", state_binding=binding)
    )
    route = _tool_channel_route(start_expr=".")
    monkeypatch.setattr(route_reply_module, "tai42_app", _FakeTemplateApp())
    monkeypatch.setattr(door_contract_module, "tai42_app", _FakeTemplateApp())

    seen: dict = {}

    class _RecordingTools(DeclaresNoRunKind):
        async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, retry=None):
            inv = current_tool_invocation()
            seen["binding"] = inv.state_binding if inv is not None else None
            seen["owner"] = inv.binding_owner if inv is not None else None
            return "ok"

    monkeypatch.setattr(accessors_module, "_tools", lambda: _RecordingTools())

    record = record_module._new_record(
        route=route,
        message_id="m-x",
        thread_id="bridge:tool-line:+15550002222",
        client_address="+15550002222",
        caller_principal=None,
        provider_message_id="PID1",
        inbound_text="hello",
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    await tool_turn_module._run_tool_turn(
        route,
        "hello",
        "bridge:tool-line:+15550002222",
        "+15550002222",
        record=record,
        locales=(),
        batch=overlap_module.Batch(lead=record, members=[record]),
        reply_window=NO_REPLY_WINDOW,
        unseen=NO_UNSEEN,
    )
    assert seen["binding"] == binding
    assert seen["owner"] == route.owner


async def test_a_tool_target_turn_drains_its_subjects_once_at_its_visit(conversations_env, monkeypatch):
    from .._drain_spy import spy_on_drains, subject_key

    spy = spy_on_drains(monkeypatch)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "done")

    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "hi",
        "PID-DRAIN",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # One drain at the turn's visit, over the turn's candidate subject, before the tool ran.
    assert spy.keys == [[subject_key("tool", "echo-tool", "thread", "bridge:tool-line:+15550002222")]]
    assert [n.message for n in channel.sends] == ["done"]


# -- the route's conversions --------------------------------------------------

_PDF, _TEXT = "application/pdf", "text/plain"
_TO_TEXT = ConversionLine(from_format=_PDF, to_format=_TEXT)


def _file(letter: str) -> MediaItem:
    return MediaItem(kind=MediaKind.DOCUMENT, url=f"{MEDIA_ROUTE_PREFIX}{media_id(letter)}", filename=f"{letter}.pdf")


@dataclass
class _Converting:
    """The platform's app with its converting tools, the files' store, and the tool the route ``line`` runs.

    ``events`` holds the steps of a turn in their order, ``ran`` each run of a converting tool as its name, the file
    it was given and who it ran as.
    """

    app: Any
    manager: FakeManager
    uploads: Uploads
    runs: RecordingRunIndexStore
    target: _FakeTools
    events: list[str]
    declared: dict[tuple[str | None, str, str], MediaConversionRecord] = field(default_factory=dict)
    ran: list[tuple[str, str, str | None]] = field(default_factory=list)
    locked: set[str] = field(default_factory=set)

    async def upload(self, letter: str) -> MediaItem:
        """A PDF a message of the thread owns."""
        named = media_id(letter)
        await self.uploads.store.put(
            named,
            mime=_PDF,
            size=8,
            sha256="abc",
            filename=f"{letter}.pdf",
            kind=MediaKind.DOCUMENT,
            storage_path=media_blob(named),
            pending=False,
            owner_channel_id="twilio",
            owner_participant_identity=ADDRESS,
            bound_record_id="m-1",
            expiry_at=time.time() + 3600,
        )
        return _file(letter)

    def serve(self, name: str, *, owner: str | None = None) -> None:
        """Serve the tool ``name``, the default of PDF to Text in ``owner``'s list, everyone's for ``None``.

        It answers ``<name> read <source>``, or fails on a file of ``locked``.
        """

        async def read(source: str):
            """Read the source."""
            self.ran.append((name, source, acting_principal()))
            if source in self.locked:
                raise ToolError("the file is locked")
            return f"{name} read {source}"

        self.app.tools.tool(force=True, name=name)(read)
        self.declared[owner, _PDF, _TEXT] = MediaConversionRecord(
            owner=owner,
            from_format=_PDF,
            to_format=_TEXT,
            tool=name,
            file_argument="source",
            is_default=True,
            declared_by="svc",
            declared_at=datetime.now(UTC),
        )

    async def route(self, *lines: ConversionLine, overlap: OverlapPolicy | None = None) -> ConversationRoute:
        """Store the route ``line``, whose tool is handed the whole payload, with ``lines``."""
        route = _tool_channel_route("line", IDENTITY, start_expr=".").model_copy(
            update={"conversions": list(lines), "overlap": overlap or OverlapPolicy()}
        )
        await self.manager.put_route(route)
        return route

    async def message(self, *attachments: MediaItem) -> ConversationRecord:
        """One message through the channel's door, its turn run to its end: its record."""
        message = await intake_module.accept(
            "twilio",
            IDENTITY,
            ADDRESS,
            ADDRESS,
            "hi",
            f"PID-{uuid4()}",
            medium_message_id=None,
            reply_to_medium_message_id=None,
            attachments=list(attachments),
        )
        await _settle()
        record = await _store().get_record(message)
        assert record is not None
        return record

    def payload(self) -> dict[str, Any]:
        """The payload of the one turn the route's tool ran."""
        [call] = self.target.calls
        return call["arguments"]

    async def shown(self, item: MediaItem, *, tool: str = "reader") -> dict[str, Any]:
        """``item`` as a payload holds it with the result ``tool`` gave for it."""
        meta = await self.uploads.meta(item.url.removeprefix(MEDIA_ROUTE_PREFIX))
        return _with_outcome(
            item,
            format=_TEXT,
            tool=tool,
            url=f"{MEDIA_ROUTE_PREFIX}{meta.converted[_TEXT].media_id}",
            text=f"{tool} read {item.url}",
        )


def _with_outcome(item: MediaItem, **outcome: str) -> dict[str, Any]:
    empty = dict.fromkeys(("format", "tool", "url", "text", "error"))
    return item.model_dump(mode="json") | {"converted": empty | outcome}


@pytest.fixture
async def converting(
    conversations_env, monkeypatch, preset_use_admitted, every_preset_has_an_owner, preset_manager_restored
) -> AsyncIterator[_Converting]:
    """The route ``line`` on the platform's own app, whose tool ``reader`` is the default of PDF to Text."""
    conversations_env.seed_route("line")
    manager = FakeManager()
    events: list[str] = []

    @asynccontextmanager
    async def bind(runs_as, **_bound):
        events.append("bind")
        identity = caller_identity(runs_as)
        with executing_as(identity):
            yield identity

    def run(_kwargs: dict) -> str:
        events.append("dispatch")
        return "done"

    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    async with on_the_platform(monkeypatch) as app, uploads_of(monkeypatch, manager) as uploads:
        register_claiming_kind(
            ClaimingKind(name=CONVERSION_MEDIA_KIND, names_media=file_names_result, retention_seconds=None)
        )
        for module in (convert, media_ingest):
            monkeypatch.setattr(module, "get_conversations_manager", lambda: manager)
        monkeypatch.setattr(route_identity_module, "bind_execution_identity", bind)
        _wire(monkeypatch, manager, FakeChannel())
        rig = _Converting(app, manager, uploads, runs, _wire_tool(monkeypatch, run), events)

        async def read_defaults(_owners: Sequence[str]) -> DefaultConversions:
            return DefaultConversions(dict(rig.declared))

        monkeypatch.setattr(convert, "read_defaults", read_defaults)
        rig.serve("reader")
        yield rig


async def test_each_file_the_payload_holds_whole_carries_its_outcome(converting: _Converting) -> None:
    own, gathered, overtaken, missed, sent, header = [await converting.upload(letter) for letter in "abcdef"]
    route = await converting.route(_TO_TEXT, overlap=OverlapPolicy(deliver="all"))

    def inbound(message_id: str, file: MediaItem) -> ConversationRecord:
        return record_module._new_record(
            route=route,
            message_id=message_id,
            thread_id=THREAD,
            client_address=ADDRESS,
            caller_principal=None,
            provider_message_id=f"P-{message_id}",
            inbound_text=message_id,
            inbound_attachments=[file],
            delivery_status=DeliveryStatus.ACCEPTED,
        )

    lead, follower, dropped = inbound("lead", own), inbound("follower", gathered), inbound("dropped", overtaken)
    message = client_record(
        "m-1", THREAD_BASE_EPOCH, status="silent", target=None, target_action="none", inbound_attachments=[missed]
    )
    choice = {
        "message": "pick one",
        "options": [{"kind": "reply", "id": "a", "text": "A"}],
        "header": header.model_dump(),
    }
    by_hand = operator_record(
        "op-1",
        THREAD_BASE_EPOCH + 1,
        operator_send=True,
        answer="the report\n\npick one",
        answer_parts=[AnswerPart(message="the report", media=[sent]), AnswerPart.model_validate(choice)],
    )
    records = [lead, follower, dropped, message, by_hand]
    stored = [record.model_dump_json() for record in records]

    await tool_turn_module._run_tool_turn(
        route,
        "dropped\n\nlead\n\nfollower",
        THREAD,
        ADDRESS,
        attachments=[overtaken, own, gathered],
        record=lead,
        locales=(),
        batch=overlap_module.Batch(lead=lead, members=[lead, follower], superseded=[dropped]),
        reply_window=NO_REPLY_WINDOW,
        unseen=ThreadUnseen(
            records=[message, by_hand],
            truncated=False,
            target=("tool", "echo-tool"),
            projected=(),
            lines=(MemoryLine("m-1", "user", "text m-1", (media_id("d"),)),),
        ),
    )

    payload = converting.payload()
    assert payload["attachments"] == [await converting.shown(item) for item in (overtaken, own, gathered)]
    assert [entry["attachments"] for entry in payload["messages"]] == [
        [await converting.shown(own)],
        [await converting.shown(gathered)],
    ]
    assert [entry["attachments"] for entry in payload["superseded"]] == [[await converting.shown(overtaken)]]
    said, answered = payload["turn"]["unseen"]["entries"]
    assert said["inbound"]["attachments"] == [await converting.shown(missed)]
    report, pick = answered["outcome"]["parts"]
    assert report["media"] == [await converting.shown(sent)]
    assert pick["header"] == await converting.shown(header)
    assert payload["turn"]["lines"] == [{"role": "user", "content": "text m-1", "attachments": [media_id("d")]}]
    # Each file ran once, wherever the payload holds it, and no record was written its outcome.
    assert sorted(source for _tool, source, _as in converting.ran) == [_file(letter).url for letter in "abcdef"]
    assert [record.model_dump_json() for record in records] == stored


async def test_a_turn_converts_once_under_the_route_s_identity_before_its_payload_is_built(
    converting: _Converting, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_unseen, convert_files, turn_payload = (
        target_module.read_unseen,
        tool_turn_module.convert_files,
        tool_turn_module.turn_payload,
    )
    converted: list[tuple[Any, ...]] = []

    async def reading(*args: Any, **kwargs: Any) -> ThreadUnseen:
        converting.events.append("missed lines")
        return await read_unseen(*args, **kwargs)

    async def noting(*args: Any) -> frozenset[str]:
        converting.events.append("convert")
        converted.append(args)
        return await convert_files(*args)

    def building(*args: Any, **kwargs: Any) -> dict[str, object]:
        converting.events.append("payload")
        return turn_payload(*args, **kwargs)

    monkeypatch.setattr(target_module, "read_unseen", reading)
    monkeypatch.setattr(tool_turn_module, "convert_files", noting)
    monkeypatch.setattr(tool_turn_module, "turn_payload", building)
    file = await converting.upload("a")
    await converting.route(_TO_TEXT)

    record = await converting.message(file)

    assert converting.events == ["missed lines", "bind", "convert", "payload", "dispatch"]
    assert converted == [(ConvertingPlace(ROUTE_KIND, "line"), [_TO_TEXT], "svc", [media_id("a")])]
    assert converting.ran == [("reader", file.url, "svc")]
    [start] = converting.runs.starts
    assert (start["door"], start["tool_name"]) == ("media-conversion", "reader")
    # The stored message and what the transcript reads of it show the file as it was sent.
    assert converting.payload()["attachments"] == [await converting.shown(file)]
    assert record.inbound_attachments == [file]
    assert record.caller_view()["inbound_attachments"] == [file.model_dump(mode="json")]


async def test_the_route_owner_s_own_private_tool_converts_under_the_route_s_identity(
    converting: _Converting, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def usable(name: str) -> None:
        if name == "private" and acting_principal() != "svc":
            raise UnreachedToolError(name)

    monkeypatch.setattr("tai42_skeleton.presets.usable.assert_dispatch_usable", usable)
    converting.serve("private", owner="svc")
    file = await converting.upload("a")
    await converting.route(_TO_TEXT)

    await converting.message(file)

    assert converting.ran == [("private", file.url, "svc")]
    assert converting.payload()["attachments"] == [await converting.shown(file, tool="private")]


async def test_a_route_without_a_line_hands_a_file_on_as_it_is_though_a_result_stands_on_it(
    converting: _Converting,
) -> None:
    file = await converting.upload("a")
    await converting.route(_TO_TEXT)
    await converting.message(file)
    converting.ran.clear()
    converting.target.calls.clear()
    await converting.route()

    await converting.message(file)

    assert converting.ran == []
    assert converting.payload()["attachments"] == [file.model_dump(mode="json")]


async def test_a_file_that_is_not_converted_says_why_and_the_turn_goes_on(
    converting: _Converting, caplog: pytest.LogCaptureFixture
) -> None:
    locked, good, gone = await converting.upload("a"), await converting.upload("b"), _file("c")
    elsewhere = MediaItem(kind=MediaKind.DOCUMENT, url="https://cdn.example/report.pdf")
    converting.locked.add(locked.url)
    await converting.route(_TO_TEXT)

    record = await converting.message(locked, good, gone, elsewhere)

    assert (record.answer_status, record.answer) == ("answered", "done")
    refusal = f"media {media_id('c')} is unknown, expired or not yours"
    assert converting.payload()["attachments"] == [
        _with_outcome(locked, format=_TEXT, tool="reader", error="the file is locked"),
        await converting.shown(good),
        _with_outcome(gone, error=refusal),
        elsewhere.model_dump(mode="json"),
    ]
    assert sorted(entry.getMessage() for entry in caplog.records if entry.name == convert.__name__) == [
        f"media conversion: the route line has a file that is gone: {refusal}",
        f"media conversion: the route line has a file that was not converted: media {media_id('a')}, PDF to Text: "
        "the file is locked",
    ]


async def test_a_person_holding_the_conversation_converts_nothing(
    converting: _Converting, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def manual(_route: ConversationRoute, _thread_id: str) -> str:
        return "manual"

    monkeypatch.setattr(target_module, "effective_mode", manual)
    file = await converting.upload("a")
    await converting.route(_TO_TEXT)

    await converting.message(file)

    assert (converting.ran, converting.target.calls) == ([], [])
    assert (await converting.uploads.meta(media_id("a"))).converted == {}
