"""The participant-facing line a failed turn carries, on every conversation door.

A target that fails with ``RunTerminalFailed(outcome, reply=...)`` (or returns ``RunFailed(reply=...)``
from a resume) has its ``reply`` shown to the participant whoever sent the turn. With no reply, a
turn the participant sent (a message) gets the route's ``reply_texts.error``, else the built-in
line; a turn the participant did not send (an event) gets no line at all. Either way the internal
detail of the opaque ``outcome`` stays in the record's ``error`` field under ``answer_status`` ``error``.
"""

from __future__ import annotations

import json
import logging

import pytest
from pydantic import ValidationError
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    PARK_COMPLETION_WITHDRAWN,
    RunTerminalFailed,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module
from tai42_skeleton.interactions.terminal_failure import failed_outcome_detail

from .._refused_characters import refused_characters
from .._textless_errors import textless_errors
from .conftest import (
    FakeChannel,
    FakeManager,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    denying_bind,
)
from .failing_turns import (
    OUTCOME,
    ROUTE_TEXT,
    accept_turn,
    event_submission,
    fire_in_delivery,
    open_channel_thread,
    raising,
)

_REPLY = "Sorry, that option is no longer available. Pick another?"

_INVALID_REPLIES = [
    pytest.param("", id="empty"),
    pytest.param("   ", id="blank"),
    pytest.param("x" * 2001, id="too-long"),
    pytest.param(5, id="non-string"),
]


# --- the one chokepoint ------------------------------------------------------------------


@pytest.mark.parametrize("participant_sent", [True, False])
def test_the_failure_line_is_the_targets_reply_whoever_sent_the_turn(participant_sent):
    failed = outcome_module._FailedOutcome(error="detail", reply=_REPLY)
    route = _tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    assert outcome_module.failure_line(route, failed, participant_sent=participant_sent, locales=("es",)) == _REPLY
    assert outcome_module.failure_line(None, failed, participant_sent=participant_sent, locales=("es",)) == _REPLY


def test_a_turn_the_participant_sent_without_a_reply_gets_the_route_text_else_the_built_in_line():
    failed = outcome_module._FailedOutcome(error="detail", reply=None)
    route = _tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    assert outcome_module.failure_line(route, failed, participant_sent=True, locales=("es",)) == ROUTE_TEXT
    assert outcome_module.failure_line(_tool_channel_route(), failed, participant_sent=True, locales=("es",)) == (
        outcome_module._ERROR_ANSWER_TEXT
    )
    assert (
        outcome_module.failure_line(None, failed, participant_sent=True, locales=("es",))
        == outcome_module._ERROR_ANSWER_TEXT
    )


def test_a_turn_no_participant_sent_without_a_reply_gets_no_line():
    failed = outcome_module._FailedOutcome(error="detail", reply=None)
    route = _tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    assert outcome_module.failure_line(route, failed, participant_sent=False, locales=("es",)) is None
    assert outcome_module.failure_line(None, failed, participant_sent=False, locales=("es",)) is None


def test_a_terminal_failure_carries_its_reply_and_the_detail():
    failed = outcome_module._terminal_failure(RunTerminalFailed(OUTCOME, reply=_REPLY))
    assert failed == outcome_module._FailedOutcome(
        error=failed_outcome_detail(OUTCOME), reply=_REPLY, failure_kind="run_failed"
    )


# --- a live turn (tool route) ------------------------------------------------------------


async def test_a_tool_turn_failing_with_a_reply_answers_with_the_reply(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME, reply=_REPLY)))

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    # The target's reply wins over the route's reply_texts.error...
    assert record.answer == _REPLY
    assert [n.message for n in channel.sends] == [_REPLY]
    # ...and the internal detail stays in the record's error field, never in the answer.
    assert record.error == failed_outcome_detail(OUTCOME)
    assert "upstream 503" not in record.answer


@refused_characters
async def test_a_tool_turn_s_failure_is_recorded_with_the_characters_a_store_refuses_replaced(
    text, held, conversations_env, monkeypatch
):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )

    def _fails(_kw):
        raise RuntimeError(text)

    _wire_tool(monkeypatch, _fails)

    record = await _store().get_record(await accept_turn())

    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"turn error: {held}")
    assert [n.message for n in channel.sends] == [ROUTE_TEXT]


@textless_errors
async def test_a_tool_turn_s_failure_whose_text_cannot_be_read_is_recorded_by_its_type(
    error, conversations_env, monkeypatch
):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    _wire_tool(monkeypatch, raising(error))

    record = await _store().get_record(await accept_turn())

    assert record is not None
    assert (record.answer_status, record.error) == ("error", f"turn error: {type(error).__name__}")
    assert [n.message for n in channel.sends] == [ROUTE_TEXT]


async def test_a_tool_turn_failing_without_a_reply_answers_with_the_route_text(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == ROUTE_TEXT
    assert record.error == failed_outcome_detail(OUTCOME)


# --- an event turn (a provider or system notice the participant did not send) ----------


async def _open_api_thread(env, monkeypatch) -> None:
    """Open the ``tool-api`` thread ``u-7`` with one ordinary api message turn."""
    env.seed_route("tool-api")
    monkeypatch.setattr(delivery_module, "_post_callback", _posting([]))
    _wire_tool(monkeypatch, lambda _kw: "seed")
    await turn_module.submit_api_message("tool-api", "u-7", "hi", "alice", wait_seconds=0, client_connected=_connected)
    await _settle()


def _posting(posted: list):
    async def _post(url, body, signature, timeout_seconds):
        posted.append(json.loads(body))
        return 200

    return _post


async def test_an_event_turn_failing_without_a_reply_delivers_nothing(conversations_env, monkeypatch, caplog):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    await open_channel_thread(conversations_env, monkeypatch, channel)
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.turn"):
        result = await turn_module.submit_event(
            "tool-line", event_submission(address="+15550002222"), "svc-int", client_connected=_connected
        )
        await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer_status == "error"
    assert record.answer is None
    assert record.answer_parts is None
    assert record.error == failed_outcome_detail(OUTCOME)
    assert channel.sends == []
    assert any(r.levelno == logging.ERROR and result.message_id in r.getMessage() for r in caplog.records)


async def test_an_event_turn_failing_with_a_reply_answers_with_the_reply(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    await open_channel_thread(conversations_env, monkeypatch, channel)
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME, reply=_REPLY)))

    result = await turn_module.submit_event(
        "tool-line", event_submission(address="+15550002222"), "svc-int", client_connected=_connected
    )
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == _REPLY
    assert record.error == failed_outcome_detail(OUTCOME)
    assert [n.message for n in channel.sends] == [_REPLY]


async def test_a_platform_error_on_an_event_turn_delivers_nothing(conversations_env, monkeypatch):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".count", reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    _wire(monkeypatch, FakeManager(route), channel)
    await open_channel_thread(conversations_env, monkeypatch, channel)
    _wire_tool(monkeypatch, lambda _kw: {"count": 42})

    result = await turn_module.submit_event(
        "tool-line", event_submission(address="+15550002222"), "svc-int", client_connected=_connected
    )
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer_status == "error"
    assert record.answer is None
    assert record.error
    assert channel.sends == []


async def test_a_form_turn_failing_before_the_target_answers_with_the_route_text(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    tools = _wire_tool(monkeypatch, lambda _kw: "unreachable")
    monkeypatch.setattr(tool_turn_module, "evaluate_door_contract", _door_contract_error)

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "submitted",
        "PID-FORM",
        medium_message_id=None,
        reply_to_medium_message_id=None,
        form={"choice": "b"},
    )
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_form == {"choice": "b"}
    assert tools.calls == []
    assert record.answer_status == "error"
    assert record.answer == ROUTE_TEXT
    assert [n.message for n in channel.sends] == [ROUTE_TEXT]


async def test_an_api_event_turn_failing_without_a_reply_waits_out_an_error_with_no_answer(
    conversations_env, monkeypatch
):
    _wire(monkeypatch, FakeManager(_tool_api_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")))
    await _open_api_thread(conversations_env, monkeypatch)
    posted: list = []
    monkeypatch.setattr(delivery_module, "_post_callback", _posting(posted))
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))

    result = await turn_module.submit_event(
        "tool-api",
        event_submission(address="alice/u-7", wait_seconds=WAIT_TIMEOUT_S),
        "alice",
        client_connected=_connected,
    )
    await _settle()

    assert result.answer is not None
    assert result.answer.status == "error"
    assert result.answer.answer is None
    assert posted == []


async def test_an_api_event_turn_failing_without_a_reply_posts_an_error_with_no_answer(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_api_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")))
    await _open_api_thread(conversations_env, monkeypatch)
    posted: list = []
    monkeypatch.setattr(delivery_module, "_post_callback", _posting(posted))
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))

    result = await turn_module.submit_event(
        "tool-api", event_submission(address="alice/u-7"), "alice", client_connected=_connected
    )
    await _settle()

    assert posted == [{"message_id": result.message_id, "thread_id": result.thread_id, "status": "error"}]
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.error == failed_outcome_detail(OUTCOME)


async def test_an_api_event_turn_failing_with_a_reply_posts_the_reply(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_api_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")))
    await _open_api_thread(conversations_env, monkeypatch)
    posted: list = []
    monkeypatch.setattr(delivery_module, "_post_callback", _posting(posted))
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME, reply=_REPLY)))

    result = await turn_module.submit_event(
        "tool-api", event_submission(address="alice/u-7"), "alice", client_connected=_connected
    )
    await _settle()

    assert posted == [
        {"message_id": result.message_id, "thread_id": result.thread_id, "status": "error", "answer": _REPLY}
    ]


# --- the completion addresses ------------------------------------------------------------


_COMPLETION_TOOLS = [
    pytest.param(turn_module.deliver_tool_completion, _tool_channel_route, "tool-line", id="tool"),
]


@pytest.mark.parametrize(("tool", "make_route", "route_name"), _COMPLETION_TOOLS)
@pytest.mark.parametrize("inbound_kind", ["message", "event"])
async def test_a_failed_completion_carrying_a_reply_delivers_the_reply(
    conversations_env, monkeypatch, tool, make_route, route_name, inbound_kind
):
    channel = FakeChannel()
    route = make_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    _wire(monkeypatch, FakeManager(route), channel)

    out = await fire_in_delivery(
        tool,
        thread_id=f"bridge:{route_name}:+15550002222",
        route_name=route_name,
        client_address="+15550002222",
        completion_id="c-1",
        result=OUTCOME,
        status=PARK_COMPLETION_FAILED,
        reply=_REPLY,
        inbound_kind=inbound_kind,
        target_name=route.target_name,
    )
    await _settle()

    assert out == {"message_id": "c-1"}
    record = await _store().get_record("c-1")
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == _REPLY
    assert record.error == failed_outcome_detail(OUTCOME)
    assert [n.message for n in channel.sends] == [_REPLY]


@pytest.mark.parametrize(("tool", "make_route", "route_name"), _COMPLETION_TOOLS)
async def test_a_failed_completion_without_a_reply_keeps_the_route_text(
    conversations_env, monkeypatch, tool, make_route, route_name
):
    channel = FakeChannel()
    route = make_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    _wire(monkeypatch, FakeManager(route), channel)

    out = await fire_in_delivery(
        tool,
        thread_id=f"bridge:{route_name}:+15550002222",
        route_name=route_name,
        client_address="+15550002222",
        completion_id="c-1",
        result=OUTCOME,
        status=PARK_COMPLETION_FAILED,
        inbound_kind="message",
        target_name=route.target_name,
    )
    await _settle()

    assert out == {"message_id": "c-1"}
    record = await _store().get_record("c-1")
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == ROUTE_TEXT
    assert record.error == failed_outcome_detail(OUTCOME)
    assert [n.message for n in channel.sends] == [ROUTE_TEXT]


@pytest.mark.parametrize(("tool", "make_route", "route_name"), _COMPLETION_TOOLS)
async def test_a_failed_completion_of_an_event_turn_without_a_reply_records_the_error_and_sends_nothing(
    conversations_env, monkeypatch, caplog, tool, make_route, route_name
):
    channel = FakeChannel()
    route = make_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    _wire(monkeypatch, FakeManager(route), channel)

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.conversations.turn"):
        out = await fire_in_delivery(
            tool,
            thread_id=f"bridge:{route_name}:+15550002222",
            route_name=route_name,
            client_address="+15550002222",
            completion_id="c-1",
            result=OUTCOME,
            status=PARK_COMPLETION_FAILED,
            inbound_kind="event",
            target_name=route.target_name,
        )
        await _settle()

    assert out == {"message_id": "c-1"}
    record = await _store().get_record("c-1")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer_status == "error"
    assert record.answer is None
    assert record.error == failed_outcome_detail(OUTCOME)
    assert record.inbound_kind == "event"
    assert "error" not in record.caller_view()
    assert channel.sends == []
    assert any(r.levelno == logging.ERROR and "c-1" in r.getMessage() for r in caplog.records)


async def test_a_completion_of_an_event_turn_whose_result_cannot_be_mapped_records_the_error_and_sends_nothing(
    conversations_env, monkeypatch
):
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".count", reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    _wire(monkeypatch, FakeManager(route), channel)

    out = await fire_in_delivery(
        turn_module.deliver_tool_completion,
        thread_id="bridge:tool-line:+15550002222",
        route_name="tool-line",
        client_address="+15550002222",
        completion_id="c-1",
        result={"count": 42},
        status=PARK_COMPLETION_SUCCEEDED,
        inbound_kind="event",
        target_name=route.target_name,
    )
    await _settle()

    assert out == {"message_id": "c-1"}
    record = await _store().get_record("c-1")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer_status == "error"
    assert record.error
    assert channel.sends == []


async def test_an_api_completion_of_an_event_turn_without_a_reply_posts_an_error_with_no_answer(
    conversations_env, monkeypatch
):
    route = _tool_api_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
    _wire(monkeypatch, FakeManager(route))
    conversations_env.seed_route("tool-api")
    posted: list = []
    monkeypatch.setattr(delivery_module, "_post_callback", _posting(posted))

    await fire_in_delivery(
        turn_module.deliver_tool_completion,
        thread_id="bridge:tool-api:u-7",
        route_name="tool-api",
        client_address="u-7",
        completion_id="c-1",
        result=OUTCOME,
        status=PARK_COMPLETION_FAILED,
        inbound_kind="event",
        target_name=route.target_name,
    )
    await _settle()

    assert posted == [{"message_id": "c-1", "thread_id": "bridge:tool-api:u-7", "status": "error"}]
    record = await _store().get_record("c-1")
    assert record is not None
    assert record.delivery_status is DeliveryStatus.DELIVERED
    assert record.error == failed_outcome_detail(OUTCOME)


@pytest.mark.parametrize(("tool", "make_route", "route_name"), _COMPLETION_TOOLS)
@pytest.mark.parametrize("reply", _INVALID_REPLIES)
async def test_a_completion_refuses_an_invalid_reply_and_writes_no_record(
    conversations_env, monkeypatch, tool, make_route, route_name, reply
):
    channel = FakeChannel()
    route = make_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with pytest.raises(ValidationError):
        await fire_in_delivery(
            tool,
            thread_id=f"bridge:{route_name}:+15550002222",
            route_name=route_name,
            client_address="+15550002222",
            completion_id="c-1",
            result=OUTCOME,
            status=PARK_COMPLETION_FAILED,
            reply=reply,
            inbound_kind="message",
            target_name=route.target_name,
        )
    await _settle()

    assert await _store().get_record("c-1") is None
    assert channel.sends == []


@pytest.mark.parametrize(("tool", "make_route", "route_name"), _COMPLETION_TOOLS)
@pytest.mark.parametrize("status", [PARK_COMPLETION_SUCCEEDED, PARK_COMPLETION_WITHDRAWN, None, "stopped"])
async def test_a_completion_refuses_a_reply_on_a_non_failed_status(
    conversations_env, monkeypatch, tool, make_route, route_name, status
):
    channel = FakeChannel()
    route = make_route()
    _wire(monkeypatch, FakeManager(route), channel)

    with pytest.raises(ValueError, match="only a failed terminal carries a reply"):
        await fire_in_delivery(
            tool,
            thread_id=f"bridge:{route_name}:+15550002222",
            route_name=route_name,
            client_address="+15550002222",
            completion_id="c-1",
            result="hello",
            status=status,
            reply=_REPLY,
            inbound_kind="message",
            target_name=route.target_name,
        )
    await _settle()

    assert await _store().get_record("c-1") is None
    assert channel.sends == []


# --- the platform-owned failures keep the fixed text --------------------------------------


async def _door_contract_error(*_args, **_kwargs):
    raise RuntimeError("door contract blew up")


def _tool_raises(_kw):
    raise RuntimeError("tool blew up")


@pytest.mark.parametrize(
    ("reply_expr", "tool_fn", "patch"),
    [
        pytest.param(None, _tool_raises, None, id="generic-exception"),
        pytest.param(None, lambda _kw: {"unexpected": "dict"}, None, id="wrong-typed-result"),
        pytest.param(".count", lambda _kw: {"count": 42}, None, id="reply-expr-error"),
        pytest.param(
            None, lambda _kw: "unreachable", ("evaluate_door_contract", _door_contract_error), id="door-contract-error"
        ),
    ],
)
async def test_a_platform_owned_tool_turn_failure_keeps_the_route_text(
    conversations_env, monkeypatch, reply_expr, tool_fn, patch
):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(
            _tool_channel_route(reply_expr=reply_expr, reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")
        ),
        channel,
    )
    _wire_tool(monkeypatch, tool_fn)
    if patch is not None:
        monkeypatch.setattr(
            route_identity_module if patch[0] == "bind_execution_identity" else tool_turn_module, *patch
        )

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == ROUTE_TEXT
    assert [n.message for n in channel.sends] == [ROUTE_TEXT]


@pytest.mark.parametrize(
    ("reply_texts", "line"),
    [
        pytest.param(reply_texts_in("es", unavailable=ROUTE_TEXT), ROUTE_TEXT, id="route-text"),
        pytest.param(None, "This line is not available right now.", id="built-in"),
    ],
)
async def test_a_tool_turn_whose_key_cannot_be_bound_answers_unavailable(
    conversations_env, monkeypatch, reply_texts, line
):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_texts=reply_texts, locale="es")), channel)
    tools = _wire_tool(monkeypatch, lambda _kw: "unreachable")
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", denying_bind)

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == "turn denied: the key carries no authority"
    assert record.answer == line
    assert [n.message for n in channel.sends] == [line]
    assert tools.calls == []


# === the route reply chokepoint ===============================================


def test_reply_text_returns_a_set_member_else_the_default():
    route = _tool_channel_route(reply_texts=reply_texts_in("es", slow_down="Más despacio."), locale="es")
    assert outcome_module.reply_text(route, "slow_down", "Slow down.", ("es-AR", "es")) == "Más despacio."
    assert outcome_module.reply_text(route, "slow_down", "Slow down.", ("it",)) == "Slow down."
    assert outcome_module.reply_text(route, "slow_down", "Slow down.", ()) == "Slow down."
    assert outcome_module.reply_text(route, "error", "Built in.", ("es",)) == "Built in."
    assert outcome_module.reply_text(_tool_channel_route(), "slow_down", "Slow down.", ("es",)) == "Slow down."
    assert outcome_module.reply_text(None, "slow_down", "Slow down.", ("es",)) == "Slow down."


def test_reply_text_refuses_an_unknown_member_loudly():
    with pytest.raises(KeyError, match="slowdown"):
        outcome_module.reply_text(None, "slowdown", "Slow down.", ())
