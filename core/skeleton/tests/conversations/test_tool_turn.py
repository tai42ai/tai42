"""The tool-target turn: payload/reply mapping, silent and error outcomes, and api-door silent delivery."""

from __future__ import annotations

import json

import pytest
from tai42_contract.template import TemplatedText
from tai42_contract.tools import RetryLevel
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils import render as door_contract_module
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.thread_ids import route_thread_id
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import route_reply as route_reply_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module
from tai42_skeleton.interactions import hand_over as hand_over_module

from .._fakes.ownership_check import admit_every_use
from .conftest import (
    NO_REPLY_WINDOW,
    NO_UNSEEN,
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _FakeTemplateApp,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    denying_bind,
)


async def test_tool_target_delivers_its_string_reply(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    tools = _wire_tool(monkeypatch, lambda kw: f"tool saw {kw['message']} from {kw['sender']}")

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    await turn_module.accept(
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

    await turn_module.accept(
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

    await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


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

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_tool_target_that_raises_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)

    def _boom(kw):
        raise RuntimeError("tool blew up")

    _wire_tool(monkeypatch, _boom)

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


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

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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
    assert record.answer == outcome_module._ERROR_ANSWER_TEXT
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_tool_target_start_expr_multi_emit_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(start_expr=".message, .sender")  # two emits
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "unreachable")

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_a_door_program_s_failure_is_logged_with_no_word_of_the_message(conversations_env, monkeypatch, caplog):
    route = _tool_channel_route(start_expr=".message | tonumber")
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "unreachable")

    message_id = await turn_module.accept(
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

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_tool_target_reply_expr_multi_emit_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".a, .b")  # two emits
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"a": "one", "b": "two"})

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_tool_target_reply_expr_non_string_is_an_error(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".count")  # emits a number
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"count": 42})

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module._ERROR_ANSWER_TEXT]


async def test_tool_target_denied_bind_is_an_error_answered_unavailable(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda kw: "unreachable")

    monkeypatch.setattr(route_identity_module, "bind_execution_identity", denying_bind)

    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)

    message_id = await turn_module.accept(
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
    assert [n.message for n in channel.sends] == [outcome_module.owed_line_text(None, "unavailable", ())]


async def test_tool_target_dispatch_is_offloaded_off_the_event_loop(conversations_env, monkeypatch):
    # A synchronous tool must run off the loop, or a blocking dispatch starves the turn
    # engine; the bridge always dispatches with offload_sync set.
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await turn_module.accept(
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

    await turn_module.accept(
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
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    await turn_module.submit_api_message(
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

    await turn_module.accept(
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
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    await turn_module.submit_api_message("chat-a", "user-7", "hi", "alice", wait_seconds=5, client_connected=_connected)
    await _settle()

    assert tools.calls[0]["arguments"] == {"r": "chat-a"}


async def test_tool_target_default_kwargs_on_the_api_door_null_line_honest_route(conversations_env, monkeypatch):
    # A no-start_expr tool route on the api door dispatches the default kwargs: the api door carries
    # no line, so our_identity and channel are null, while the route name is honest (never null).
    route = _tool_api_route(route_name="chat-a")
    _wire(monkeypatch, FakeManager(route))
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    await turn_module.submit_api_message("chat-a", "user-7", "hi", "alice", wait_seconds=5, client_connected=_connected)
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
        delivery_module,
        "_post_callback",
        _accepting_callback(posted, record=lambda url, body, signature: (url, signature, json.loads(body))),
    )

    result = await turn_module.submit_api_message(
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
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback(posted))

    result = await turn_module.submit_api_message(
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

    await turn_module.accept(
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
