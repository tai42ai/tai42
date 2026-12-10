"""The result checks a route declares: at its live start and on a receiver-less resume.

Each check refuses exactly what the mapping it stands for refuses, with the same text: the live
route's check what the turn's mapping of the run's final result refuses, a completion's check what
:func:`deliver_tool_completion` or :func:`deliver_agent_completion` maps as a failed outcome.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.conversations import ConversationRoute
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED, DeliveryAddress
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ResultRefused, current_tool_invocation

from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn.outcome import _FailedOutcome, _ResolvedOutcome, _SilentOutcome
from tai42_skeleton.conversations.turn.tool_turn import _tool_outcome_of_result, reply_check
from tai42_skeleton.runs.chokepoint import delivery_fire

from .conftest import (
    FakeChannel,
    FakeManager,
    _channel_route,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
)

_THREAD = "bridge:tool-line:+15550002222"
_TURN: dict[str, object] = {"kind": "message"}


def _wired_route(monkeypatch: pytest.MonkeyPatch, reply_expr: str | None) -> ConversationRoute:
    route = _tool_channel_route(reply_expr=reply_expr)
    _wire(monkeypatch, FakeManager(route), FakeChannel())
    return route


# Each unmappable result with a fragment of the mapping's own refusal text.
_UNMAPPABLE = [
    ({"result": {"reply": {"not": "a string"}}}, "emitted dict"),
    ({"result": {"reply": []}}, "emitted an empty array"),
    ({"result": {"reply": ["  "]}}, "is a blank string"),
    ({"result": {"reply": [{"message": "x", "unknown": 1}]}}, "is not a valid part"),
]


@pytest.mark.parametrize(("result", "refusal"), _UNMAPPABLE)
async def test_reply_check_refuses_what_the_turns_mapping_refuses_with_its_text(
    env, monkeypatch, result, refusal
) -> None:
    route = _wired_route(monkeypatch, ".result.reply")
    outcome = await _tool_outcome_of_result(route, result, turn=_TURN, parked=[])
    assert isinstance(outcome, _FailedOutcome)
    assert refusal in outcome.error
    with pytest.raises(ResultRefused) as caught:
        await reply_check(route, _TURN, [])(result)
    assert caught.value.reason == outcome.error


@pytest.mark.parametrize(
    ("result", "refusal"), [(42, "returned int"), ({"a": 1}, "returned dict"), ([], "empty array")]
)
async def test_reply_check_with_no_reply_expr_refuses_what_the_pass_through_refuses(
    env, monkeypatch, result, refusal
) -> None:
    route = _wired_route(monkeypatch, None)
    outcome = await _tool_outcome_of_result(route, result, turn=_TURN, parked=[])
    assert isinstance(outcome, _FailedOutcome)
    assert refusal in outcome.error
    with pytest.raises(ResultRefused) as caught:
        await reply_check(route, _TURN, [])(result)
    assert caught.value.reason == outcome.error


@pytest.mark.parametrize(
    ("result", "kind"),
    [
        ({"result": {"reply": "an answer"}}, _ResolvedOutcome),
        ({"result": {"reply": ["one", {"message": "two"}]}}, _ResolvedOutcome),
        ({"result": {"reply": None}}, _SilentOutcome),
    ],
)
async def test_reply_check_passes_what_the_turn_maps(env, monkeypatch, result, kind) -> None:
    route = _wired_route(monkeypatch, ".result.reply")
    assert isinstance(await _tool_outcome_of_result(route, result, turn=_TURN, parked=[]), kind)
    await reply_check(route, _TURN, [])(result)


async def test_reply_check_reads_the_turn_and_parked_the_turn_maps_with(env, monkeypatch) -> None:
    route = _wired_route(monkeypatch, 'if ($turn.kind == "message" and $parked == []) then .r else 1 end')
    await reply_check(route, _TURN, [])({"r": "ok"})
    with pytest.raises(ResultRefused):
        await reply_check(route, {"kind": "event"}, [])({"r": "ok"})


async def test_a_tool_route_deposits_its_check_around_the_start(env, monkeypatch) -> None:
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply")
    _wire(monkeypatch, FakeManager(route), channel)
    deposits: list[Any] = []

    def _start(kw: dict) -> dict:
        deposits.append(current_tool_invocation())
        return {"result": {"reply": "fine"}}

    _wire_tool(monkeypatch, _start)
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

    (invocation,) = deposits
    assert invocation is not None
    assert invocation.tool_name == "echo-tool"
    assert invocation.result_check is not None
    await invocation.result_check({"result": {"reply": "fine"}})
    with pytest.raises(ResultRefused) as caught:
        await invocation.result_check({"result": {"reply": {"not": "a string"}}})
    assert caught.value.reason.startswith("reply_expr error: ")
    assert "fine" in [n.message for n in channel.sends]


# --- the receiver-less resume ----------------------------------------------------------------------


def _address(**context: Any) -> DeliveryAddress:
    return DeliveryAddress(
        tool=turn_module.DELIVER_TOOL_COMPLETION_NAME,
        context={"inbound_kind": "message", "target_name": "echo-tool", **context},
        thread_id=_THREAD,
    )


async def test_the_completion_check_refuses_what_the_completion_maps_as_failed_with_its_text(env, monkeypatch) -> None:
    channel = FakeChannel()
    route = _tool_channel_route(reply_expr=".result.reply")
    _wire(monkeypatch, FakeManager(route), channel)
    result = {"result": {"reply": {"not": "a string"}}}

    with delivery_fire("u1"):
        await turn_module.deliver_tool_completion(
            thread_id=_THREAD,
            completion_id="u1",
            result=result,
            status=PARK_COMPLETION_SUCCEEDED,
            inbound_kind="message",
            target_name="echo-tool",
        )
    await _settle()
    record = await _store().get_record("u1")
    assert record is not None
    assert record.error is not None
    assert "emitted dict" in record.error

    check = turn_module.tool_completion_check(_address())
    assert check is not None
    with pytest.raises(ResultRefused) as caught:
        await check(result)
    assert caught.value.reason == record.error


async def test_the_completion_check_passes_what_the_completion_delivers(env, monkeypatch) -> None:
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply")), channel)
    check = turn_module.tool_completion_check(_address())
    assert check is not None
    await check({"result": {"reply": "the deferred answer"}})
    await check({"result": {"reply": None}})
    assert channel.sends == []


async def test_the_completion_check_raises_on_a_vanished_route_as_the_completion_does(env, monkeypatch) -> None:
    _wire(monkeypatch, FakeManager(_tool_channel_route(reply_expr=".result.reply")), FakeChannel())
    check = turn_module.tool_completion_check(_address(route_name="tool-gone"))
    assert check is not None
    with pytest.raises(turn_module.CompletionDeliveryError):
        await check({"result": {"reply": "x"}})


def test_an_address_with_no_thread_declares_no_completion_check() -> None:
    address = DeliveryAddress(tool=turn_module.DELIVER_TOOL_COMPLETION_NAME, context=None, thread_id=None)
    assert turn_module.tool_completion_check(address) is None


# --- the agent completion --------------------------------------------------------------------------

_AGENT_THREAD = "bridge:line:+15550002222"


def _agent_route(reply_expr: str | None) -> ConversationRoute:
    route = _channel_route()
    return route if reply_expr is None else route.model_copy(update={"reply_expr": TemplatedText(content=reply_expr)})


def _agent_address() -> DeliveryAddress:
    return DeliveryAddress(
        tool=turn_module.COMPLETION_TOOL_NAME,
        context={"inbound_kind": "message", "target_name": "echo"},
        thread_id=_AGENT_THREAD,
    )


@pytest.mark.parametrize(
    ("reply_expr", "value", "refusal"),
    [
        (".reply", {"reply": []}, "emitted an empty array"),
        (None, "  ", "agent produced an empty answer"),
        (None, None, "agent produced an empty answer"),
    ],
    ids=["unmappable", "blank", "no-result"],
)
async def test_the_agent_completion_check_refuses_what_its_mapping_refuses(
    env, monkeypatch, reply_expr, value, refusal
) -> None:
    _wire(monkeypatch, FakeManager(_agent_route(reply_expr)), FakeChannel())

    with delivery_fire("a1"):
        await turn_module.deliver_agent_completion(
            thread_id=_AGENT_THREAD,
            completion_id="a1",
            result=value,
            status=PARK_COMPLETION_SUCCEEDED,
            inbound_kind="message",
            target_name="echo",
        )
    await _settle()
    record = await _store().get_record("a1")
    assert record is not None
    assert record.error is not None
    assert refusal in record.error

    check = turn_module.agent_completion_check(_agent_address())
    assert check is not None
    with pytest.raises(ResultRefused) as caught:
        await check(value)
    assert caught.value.reason == record.error


async def test_the_agent_completion_check_passes_what_the_completion_delivers(env, monkeypatch) -> None:
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_agent_route(".reply")), channel)
    check = turn_module.agent_completion_check(_agent_address())
    assert check is not None
    await check({"reply": "the deferred answer"})
    await check({"reply": None})
    assert channel.sends == []


async def test_a_failed_turn_rebuild_is_a_refusal_of_the_agent_completion(env, monkeypatch) -> None:
    _wire(monkeypatch, FakeManager(_agent_route(".reply")), FakeChannel())

    async def _rebuild_fails(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("window read failed")

    monkeypatch.setattr(completion_delivery_module, "_rebuilt_turn", _rebuild_fails)
    check = turn_module.agent_completion_check(_agent_address())
    assert check is not None
    with pytest.raises(ResultRefused) as caught:
        await check({"reply": "x"})
    assert caught.value.reason == "mapping the resumed agent result failed: RuntimeError('window read failed')"


def test_an_agent_address_with_no_thread_declares_no_completion_check() -> None:
    address = DeliveryAddress(tool=turn_module.COMPLETION_TOOL_NAME, context=None, thread_id=None)
    assert turn_module.agent_completion_check(address) is None
