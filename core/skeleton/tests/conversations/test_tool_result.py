"""A tool run's outcome at a conversation turn: a RAISED failure, a returned success, a park, the shape diagnostic.

A failure RAISES ``RunTerminalFailed`` carrying the driver's outcome as an OPAQUE payload — the turn
records the payload WHOLE and delivers the route's client-safe error, never reading a key inside it.
A RETURNED value is a success the route's ``reply_expr`` maps with NO status inspection, so a dict
whose own ``status`` reads failure-adjacent still maps. A still-parked run is a typed
``SuspendedInteraction`` the visit normalises to a silent turn.
"""

from __future__ import annotations

import json
import logging

import pytest
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED, RunTerminalFailed, SuspendedInteraction
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.completion_target import DELIVER_TOOL_COMPLETION_NAME
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import tool_result as tool_result_module
from tai42_skeleton.interactions import terminal_failure as terminal_failure_module
from tai42_skeleton.states.context import current_state_context

from .conftest import (
    _TURN_LOGGER,
    FakeChannel,
    FakeManager,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
)


def _raise(outcome):
    """A tool-run callable that RAISES ``RunTerminalFailed`` with ``outcome`` as its opaque payload."""

    def _fn(_kw):
        raise RunTerminalFailed(outcome)

    return _fn


@pytest.mark.parametrize("status", ["aborted", "stopped", "error"])
async def test_a_raised_failure_is_an_error_turn(conversations_env, monkeypatch, status):
    # A failed terminal RAISES RunTerminalFailed; the turn records its payload and delivers the
    # route's client-safe error — the half-finished run is never answered as a completed one.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, _raise({"status": status, "result": {"reply": "half-finished"}}))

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
    # The failure stays diagnosable (the whole payload is recorded)...
    assert record.error is not None
    assert status in record.error
    # ...and the partial payload never reached the participant.
    assert record.answer == built_in_text("error")
    assert [n.message for n in channel.sends] == [built_in_text("error")]


async def test_a_raised_failures_payload_is_recorded_whole_and_opaque(conversations_env, monkeypatch):
    # The turn records the payload WHOLE — every field the driver wrote, verbatim — never pulling
    # ``error_kind`` / ``missing_results`` / ``session_id`` out by name. The whole dict's repr is
    # the detail, so a token in any field survives, and the partial ``result`` is recorded too (it
    # is part of the opaque payload the driver owns), never delivered.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(
        monkeypatch,
        _raise(
            {
                "status": "error",
                "result": {"reply": "half-finished"},
                "error": "task raised at step two",
                "error_kind": "task_failure",
                "missing_results": ["gamma-call-id"],
                "session_id": "run-quebec",
            }
        ),
    )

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
    assert record.error is not None
    # The whole payload is recorded opaquely — its fields appear in the detail without being keyed.
    for fragment in ("task raised at step two", "task_failure", "gamma-call-id", "run-quebec"):
        assert fragment in record.error
    # The partial payload is never delivered to the participant.
    assert record.answer == built_in_text("error")


async def test_a_raised_failures_payload_is_capped_with_a_truncation_marker(conversations_env, monkeypatch):
    # A payload large enough to bloat the record is clipped — and says so, so a truncated detail
    # never reads as a complete one.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, _raise({"status": "error", "error": "boom-" + "x" * 10_000}))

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
    assert record.error is not None
    assert terminal_failure_module.FAILED_OUTCOME_DETAIL_ELLIPSIS in record.error
    # Bounded by the cap plus the surrounding detail wording, nowhere near the 10KB value.
    assert len(record.error) < 2 * terminal_failure_module.FAILED_OUTCOME_DETAIL_LIMIT
    assert "boom-" in record.error


async def test_a_raised_failure_uses_the_route_reply_texts_error(conversations_env, monkeypatch):
    # A raised failure is surfaced with the route's own participant-facing wording when it carries one.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    channel = FakeChannel()
    route = _tool_channel_route(
        reply_expr=".result.reply // null", reply_texts=reply_texts_in("es", error=spanish), locale="es"
    )
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, _raise({"status": "aborted", "result": {"reply": "half-finished"}}))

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
    assert [n.message for n in channel.sends] == [spanish]


@pytest.mark.parametrize("status", ["aborted", "stopped", "error", "suspended", "interrupt", "queued"])
async def test_a_returned_dict_with_a_status_key_is_delivered_as_a_success(conversations_env, monkeypatch, status):
    # A RETURNED value is a SUCCESS the route maps with NO status inspection — the turn is the
    # neutral consumer: a success payload that happens to carry a ``status`` key (any value) is a
    # plain field that keeps mapping, never mistaken for a failure or a pause.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: {"status": status, "result": {"reply": "the real answer"}})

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
    assert record.answer == "the real answer"
    assert [n.message for n in channel.sends] == ["the real answer"]


def _park() -> SuspendedInteraction:
    """A still-parked typed value a tool returns for a user-only async park (no caller asks)."""
    return SuspendedInteraction(interaction_id="i-async", interaction_ids=["i-async"], caller_interaction_ids=[])


async def test_a_parked_typed_value_ends_the_turn_silently(conversations_env, monkeypatch):
    # A still-parked run returns a SuspendedInteraction typed value; the visit normalises a
    # user-only park to a silent turn — no reply, no error reply — and the real reply delivers out
    # of band when the resume drives past the pause.
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route), channel)
    _wire_tool(monkeypatch, lambda kw: _park())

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
    assert channel.sends == []


async def test_a_mapping_failure_logs_the_value_free_result_shape(conversations_env, monkeypatch, caplog):
    # A success terminal whose flagged outputs ride DIRECTLY under `result` (no `result.outputs`
    # level) mapped by a reply_expr reading a stale `.result.outputs.*` path: the guard raises and
    # the turn takes the mapping-failure arm. The diagnostic names the shape mismatch while NEVER
    # logging a participant-content value.
    guard = (
        ".result.outputs.compose_messages as $c "
        "| if (($c // []) | length) == 0 "
        'then error("the turn finished without a reply payload (outputs.compose_messages is empty)") '
        "else $c end"
    )
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=guard)
    _wire(monkeypatch, FakeManager(route), channel)
    secret = "PARTICIPANTSECRET-zulu-must-not-be-logged"
    envelope = {
        "status": "success",
        "result": {"compose_messages": {"messages": [{"text": secret}]}, "extract_todo": {"items": []}},
        "missing_results": ["build_state_language", "build_state_consent"],
    }
    _wire_tool(monkeypatch, lambda kw: envelope)

    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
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
    assert "reply_expr" in record.error
    assert record.answer == built_in_text("error")

    shape_logs = [
        r.getMessage()
        for r in caplog.records
        if r.name == _TURN_LOGGER and "had shape:" in r.getMessage() and "tool-line" in r.getMessage()
    ]
    assert len(shape_logs) == 1
    shape = shape_logs[0]
    assert "keys=['missing_results', 'result', 'status']" in shape
    assert "result: type=dict keys=['compose_messages', 'extract_todo']" in shape
    assert "missing_results: type=list len=2 first=str" in shape
    assert "success" not in shape
    assert secret not in shape
    assert all(secret not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("reply_expr", "failed_with"),
    [
        pytest.param(None, "ValueError", id="a malformed part"),
        pytest.param(".", "_ReplyArrayError", id="a program's malformed part"),
        pytest.param(".[0].note | error", "JqEvaluationError", id="a raising program"),
    ],
)
async def test_a_result_that_maps_to_no_reply_leaves_none_of_its_content_in_the_log(
    conversations_env, monkeypatch, caplog, reply_expr, failed_with
):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=reply_expr)), channel)
    secret = "PRIVATE-zulu"
    _wire_tool(monkeypatch, lambda kw: [{"message": "hello", "note": secret}])

    with caplog.at_level(logging.DEBUG):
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
    # The formatted log, tracebacks included.
    assert secret not in caplog.text
    assert [logged.getMessage() for logged in caplog.records if logged.levelno == logging.ERROR] == [
        "conversations: mapping the run's result to a reply for route 'tool-line' failed with "
        f"{failed_with}; the result had shape: type=list len=1 first=dict"
    ]


async def test_result_shape_is_a_value_free_structural_walk():
    # The descriptor walks the structure two levels deep: key NAMES at both levels, each value at
    # the second level as its type and approximate serialized size, a list as its length and first
    # element's type, a scalar as its type and length. It reads no named key and renders no value —
    # not a participant's text, and not a status token either.
    secret = "PLAINTEXT-should-never-appear"
    outputs = {"compose_messages": [{"text": secret}]}
    shape = tool_result_module._result_shape(
        {
            "status": "succeeded-token",
            "result": {"outputs": outputs, "note": secret},
            "missing_results": ["compose_messages", "extract_todo"],
        }
    )
    assert shape == (
        "type=dict keys=['missing_results', 'result', 'status'] {"
        "missing_results: type=list len=2 first=str; "
        "result: type=dict keys=['note', 'outputs'] {"
        f"note: type=str size={len(json.dumps(secret))}; "
        f"outputs: type=dict size={len(json.dumps(outputs))}"
        "}; "
        "status: type=str len=15"
        "}"
    )
    assert secret not in shape
    assert "succeeded-token" not in shape


async def test_result_shape_degrades_without_rendering_a_value():
    # A non-dict result is its type and its length when it has one, never a repr of the value.
    assert tool_result_module._result_shape("the reply text") == "type=str len=14"
    assert tool_result_module._result_shape(42) == "type=int"
    assert tool_result_module._result_shape([]) == "type=list len=0"
    # A second-level value no encoder renders reports size -1 rather than its content.
    assert tool_result_module._result_shape({"result": {"odd": {(1, 2): "x"}}}) == (
        "type=dict keys=['result'] {result: type=dict keys=['odd'] {odd: type=dict size=-1}}"
    )


async def test_result_shape_caps_the_key_names_per_level():
    wide = {f"k{index:03d}": index for index in range(60)}
    shape = tool_result_module._result_shape(wide)

    assert shape.startswith(f"type=dict keys={sorted(wide)[:40]} {{")
    assert "k040" not in shape


async def test_a_parked_typed_value_binds_completion_and_delivers_on_resume(conversations_env, monkeypatch):
    # End-to-end: a parked run returns a SuspendedInteraction, the turn ends silently, and the
    # generic tool-route completion is bound around the dispatch naming THIS thread — so when the
    # resume drives past the pause and fires deliver_tool_completion, the route's reply_expr maps the
    # final result and it is delivered back into the thread.
    from tai42_contract.interactions import get_park_completion

    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.outputs.compose_messages")
    _wire(monkeypatch, FakeManager(route), channel)

    bound: list = []

    def _pause(kw):
        bound.append((get_park_completion(), current_state_context()))
        return _park()

    _wire_tool(monkeypatch, _pause)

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
    assert len(bound) == 1
    address, park_context = bound[0]
    assert address.tool == DELIVER_TOOL_COMPLETION_NAME
    assert park_context is not None
    thread_id = park_context.thread
    assert thread_id == "bridge:tool-line:+15550002222"
    assert address.context is not None
    assert address.context["route_name"] == "tool-line"

    from tai42_skeleton.runs.chokepoint import delivery_fire

    with delivery_fire("c-resume"):
        out = await completion_delivery_module.deliver_tool_completion(
            thread_id=thread_id,
            route_name="tool-line",
            client_address="+15550002222",
            inbound_kind="message",
            target_name="echo-tool",
            completion_id="c-resume",
            result={"result": {"outputs": {"compose_messages": "your quote is ready"}}},
            status=PARK_COMPLETION_SUCCEEDED,
        )
    await _settle()
    assert out == {"message_id": "c-resume"}
    delivered = await _store().get_record("c-resume")
    assert delivered is not None
    assert delivered.answer == "your quote is ready"
    assert delivered.delivery_status is DeliveryStatus.DELIVERED
    assert "your quote is ready" in [n.message for n in channel.sends]


async def test_a_parked_typed_value_over_the_api_door_delivers_a_silent_marker(conversations_env, monkeypatch):
    # Parity over the api door: an api-door tool turn that parks returns the explicit silent marker
    # through the durable machine (the door promised a callback), never an error notice.
    route = _tool_api_route(reply_expr=".result.reply // null")
    _wire(monkeypatch, FakeManager(route))
    _wire_tool(monkeypatch, lambda kw: _park())

    async def _post(url, body, signature, timeout_seconds):
        return 200

    monkeypatch.setattr(delivery_api_module, "_post_callback", _post)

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
