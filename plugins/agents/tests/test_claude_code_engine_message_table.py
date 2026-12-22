"""The table from Claude Code's messages to the session's events, read through the SDK's own parser."""

from __future__ import annotations

from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    UserMessage,
)
from tai42_contract.agent_kinds.events import EngineToolResult, KindFailure

from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.message_table import (
    MessageTable,
    Owner,
    error_event,
    error_failing_its_turn,
    is_echo,
    owner_of,
    result_events,
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous
from ._claude_sdk_fake import messages_of

RATE_LIMIT = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}


async def _message(frame: frames.Frame) -> Any:
    (message,) = await messages_of(frame)
    return message


async def _events(*played: frames.Frame) -> list[tuple[str, dict[str, Any]]]:
    table = MessageTable()
    events: list[tuple[str, dict[str, Any]]] = []
    for message in await messages_of(*played):
        assert isinstance(message, StreamEvent | AssistantMessage | UserMessage)
        events += [(event.name, event.data) for event in table.events(message)]
    return events


@pytest.mark.parametrize(
    ("frame", "owner"),
    [
        (frames.text_delta("a"), Owner.TURN),
        (frames.assistant(frames.text("a")), Owner.TURN),
        (frames.echo("u", "a"), Owner.TURN),
        (frames.tool_result("c", "a"), Owner.TURN),
        (frames.result("u"), Owner.TURN),
        (frames.text_delta("a", parent_tool_use_id="t"), Owner.AGENT),
        (frames.assistant(frames.text("a"), parent_tool_use_id="t"), Owner.AGENT),
        (frames.tool_result("c", "a", parent_tool_use_id="t"), Owner.AGENT),
        (frames.task_started("k", run_id="r", tool_use_id="t"), Owner.TASK),
        (frames.task_updated("k", run_id="r", patch={"status": "completed"}), Owner.TASK),
        (frames.task_notification("k", run_id="r", tool_use_id="t"), Owner.TASK),
        (frames.task_progress("k", run_id="r", tool_use_id="t"), Owner.ENGINE),
        (frames.init(), Owner.ENGINE),
        (frames.state_changed("idle"), Owner.ENGINE),
        (frames.bridge_state("ready", detail=""), Owner.ENGINE),
        (frames.conversation_reset("b"), Owner.ENGINE),
        (RATE_LIMIT, Owner.ENGINE),
    ],
    ids=lambda value: value.get("subtype", value["type"]) if isinstance(value, dict) else value.name,
)
@asynchronous
async def test_whose_each_message_is(frame: frames.Frame, owner: Owner) -> None:
    assert owner_of(await _message(frame)) is owner


@pytest.mark.parametrize(
    ("frame", "echoes"),
    [
        (frames.echo("u", "a"), True),
        (frames.interrupted_note(), True),
        (frames.tool_result("c", "a"), False),
        (frames.echo("u", "a") | {"parent_tool_use_id": "t"}, False),
        (frames.assistant(frames.text("a")), False),
    ],
)
@asynchronous
async def test_an_echo_is_a_user_row_of_no_tool_and_no_agent(frame: frames.Frame, echoes: bool) -> None:
    assert is_echo(await _message(frame)) is echoes


@asynchronous
async def test_a_text_delta_is_a_message_delta_a_thinking_delta_a_reasoning_delta_and_no_other_is_anything() -> None:
    played = [
        frames.stream_event({"type": "message_start", "message": {}}),
        frames.stream_event({"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta"}}),
        frames.thinking_delta("hm"),
        frames.stream_event({"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta"}}),
        frames.text_delta("he"),
        frames.stream_event({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
    ]
    assert await _events(*played) == [("reasoning.delta", {"text": "hm"}), ("message.delta", {"text": "he"})]


@pytest.mark.parametrize("carried", [{"estimated_tokens": 12}, {"thinking": ""}])
@asynchronous
async def test_a_thinking_delta_with_no_text_makes_no_event(carried: dict[str, Any]) -> None:
    event = {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", **carried}}
    assert await _events(frames.stream_event(event)) == []


@asynchronous
async def test_the_engines_own_tool_makes_its_call_and_its_result() -> None:
    events = await _events(
        frames.assistant(frames.text("so"), frames.tool_use("c", "Bash", {"command": "ls"})),
        frames.tool_result("c", "a file"),
        frames.tool_result("c", "again"),
    )
    assert events == [
        ("tool.call", {"call_id": "c", "name": "Bash", "arguments": {"command": "ls"}}),
        ("tool.result", {"call_id": "c", "name": "Bash", "ok": True, "result": "a file"}),
    ]


@asynchronous
async def test_the_bridges_tools_and_the_thinking_and_the_text_make_no_event() -> None:
    thinking = {"type": "thinking", "thinking": "hm", "signature": "s"}
    events = await _events(
        frames.assistant(thinking, frames.text("so"), frames.tool_use("c", "mcp__tai42__echo", {})),
        frames.tool_result("c", "echoed"),
        frames.echo("u", "a person's words"),
    )
    assert events == []


@pytest.mark.parametrize(
    ("content", "error"),
    [
        ("no such file", "no such file"),
        ([frames.text("no such"), {"type": "image"}, frames.text("file")], "no such\nfile"),
        ([], "the tool Bash failed and said nothing"),
        ("  ", "the tool Bash failed and said nothing"),
    ],
)
@asynchronous
async def test_a_failed_tools_error_is_a_text(content: str | list[frames.Frame], error: str) -> None:
    played = [frames.assistant(frames.tool_use("c", "Bash", {})), frames.tool_result("c", content, is_error=True)]
    (_, (name, data)) = await _events(*played)
    assert (name, data) == ("tool.result", {"call_id": "c", "name": "Bash", "ok": False, "error": error})
    EngineToolResult.model_validate(data)


async def _result_events(
    frame: frames.Frame, *, is_interrupted: bool = False, ends_turn: bool = True
) -> list[tuple[str, dict[str, Any]]]:
    message = await _message(frame)
    assert isinstance(message, ResultMessage)
    events = result_events(
        message, is_interrupted=is_interrupted, ends_turn=ends_turn, with_log_tail=lambda text: f"{text}\nthe log"
    )
    return [(event.name, event.data) for event in events]


@asynchronous
async def test_a_results_text_is_the_final_message() -> None:
    assert await _result_events(frames.result(text="done")) == [("message.final", {"text": "done", "structured": None})]


@asynchronous
async def test_a_structured_result_is_the_final_message_with_its_text_or_without() -> None:
    frame = frames.result(text="") | {"structured_output": {"a": 1}}
    assert await _result_events(frame) == [("message.final", {"text": "", "structured": {"a": 1}})]


@asynchronous
async def test_a_result_that_says_nothing_makes_no_event() -> None:
    assert await _result_events(frames.result(text="")) == []


@pytest.mark.parametrize("subtype", ["error_max_turns", "error_max_budget_usd"])
@asynchronous
async def test_a_bound_is_named_by_its_subtype(subtype: str) -> None:
    events = await _result_events(frames.error_result(subtype=subtype, errors=["Reached"]))
    message = f"the turn ended at its bound: {subtype}"
    assert events == [("error", {"code": "turn_bound", "message": message, "fails_turn": True})]


@pytest.mark.parametrize(
    ("frame", "message"),
    [
        (frames.error_result(subtype="error_during_execution", errors=["a", "b"]), "a; b"),
        (frames.result(text="API Error: 500") | {"is_error": True}, "API Error: 500"),
        (
            frames.error_result(subtype="error_during_execution", errors=[]),
            "the engine ended the turn with error_during_execution",
        ),
    ],
)
@asynchronous
async def test_any_other_error_carries_what_the_engine_said_and_the_log(frame: frames.Frame, message: str) -> None:
    name, data = (await _result_events(frame))[-1]
    failure = {"code": "engine_result_error", "message": f"{message}\nthe log", "fails_turn": True}
    assert (name, data) == ("error", failure)
    KindFailure.model_validate(data)


@pytest.mark.parametrize("terminal_reason", ["aborted_streaming", "aborted_tools"])
@asynchronous
async def test_an_aborted_result_of_an_interrupted_turn_makes_no_error(terminal_reason: str) -> None:
    frame = frames.error_result(subtype="error_during_execution", errors=["a"], terminal_reason=terminal_reason)
    events = await _result_events(frame | {"result": "half"}, is_interrupted=True)
    assert events == [("message.final", {"text": "half", "structured": None})]


@pytest.mark.parametrize("subtype", ["error_max_turns", "error_max_budget_usd"])
@asynchronous
async def test_an_interrupted_turn_that_met_its_bound_is_named_by_it(subtype: str) -> None:
    frame = frames.error_result(subtype=subtype, errors=["Reached"], terminal_reason="aborted_streaming")
    events = await _result_events(frame, is_interrupted=True)
    message = f"the turn ended at its bound: {subtype}"
    assert events == [("error", {"code": "turn_bound", "message": message, "fails_turn": True})]


@pytest.mark.parametrize("terminal_reason", ["api_error", None])
@asynchronous
async def test_an_interrupted_turns_result_that_no_abort_ended_is_an_error(terminal_reason: str | None) -> None:
    frame = frames.error_result(subtype="error_during_execution", errors=["a"], terminal_reason=terminal_reason)
    events = await _result_events(frame, is_interrupted=True)
    assert events == [("error", {"code": "engine_result_error", "message": "a\nthe log", "fails_turn": True})]


@pytest.mark.parametrize("terminal_reason", ["aborted_streaming", "aborted_tools"])
@asynchronous
async def test_an_aborted_result_of_a_turn_no_interrupt_was_sent_for_is_an_error(terminal_reason: str) -> None:
    frame = frames.error_result(subtype="error_during_execution", errors=["a"], terminal_reason=terminal_reason)
    events = await _result_events(frame)
    assert events == [("error", {"code": "engine_result_error", "message": "a\nthe log", "fails_turn": True})]


@pytest.mark.parametrize("subtype", ["error_max_turns", "error_during_execution"])
@asynchronous
async def test_an_error_result_that_ends_no_turn_fails_none(subtype: str) -> None:
    ((name, data),) = await _result_events(frames.error_result(subtype=subtype, errors=["a"]), ends_turn=False)
    assert (name, "fails_turn" in data) == ("error", False)


def test_an_error_event_carries_its_code_and_text_and_whether_it_fails_its_turn() -> None:
    event = error_event(ErrorCode.RESUME_FAILED, "no such conversation")
    failure = {"code": "resume_failed", "message": "no such conversation"}
    assert (event.name, event.data) == ("error", failure)
    failing = error_failing_its_turn(event)
    assert (failing.name, failing.data) == ("error", {**failure, "fails_turn": True})
    assert event.data == failure
