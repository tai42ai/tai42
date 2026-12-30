"""A model call driven to its end: its answer, its figures, its thread and the ends that are no answer."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import ToolException
from tai42_kit.llm.stream_projection import LoopEvent

from tai42_skeleton.operations.model_call.errors import (
    ProviderRefusalError,
    StepBoundReachedError,
    StructuredOutputSpentError,
)
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.operations.model_call.operation import CallReport, reporting_call
from tai42_skeleton.tools.binding.errors import UnreachedToolError

from ..._fakes.scripted_chat import answer, call
from ._rig import Rig, RigTool, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


async def test_a_call_answers_with_the_models_text_and_reports_its_row_and_figures(rig: Rig) -> None:
    rig.script(answer("hello there", usage=(7, 4)))
    report = CallReport()
    with reporting_call(report):
        assert await rig.call(input={"text": "hi"}) == "hello there"
    assert report.run_id == "run-1"
    assert report.end is not None
    assert report.end.usage == {"input_tokens": 7, "output_tokens": 4, "cost_usd": None}


async def test_a_second_call_on_a_thread_goes_on_from_the_first(rig: Rig) -> None:
    rig.script(answer("noted"))
    second = rig.script(answer("you said blue"))
    await rig.call(input={"text": "my colour is blue"}, thread="notes")
    assert await rig.call(input={"text": "what is my colour?"}, thread="notes") == "you said blue"
    assert [m.text for m in second.sent[0] if isinstance(m, HumanMessage)] == [
        "my colour is blue",
        "what is my colour?",
    ]


async def test_two_principals_naming_one_thread_hold_two_threads(rig: Rig) -> None:
    rig.script(answer("one"))
    other = rig.script(answer("two"))
    await rig.call(principal="alice", input={"text": "alice's line"}, thread="notes")
    await rig.call(principal="bob", input={"text": "bob's line"}, thread="notes")
    assert len([m for m in other.sent[0] if isinstance(m, HumanMessage)]) == 1
    [saver] = rig.savers.values()
    names = {item.config.get("configurable", {}).get("thread_id") for item in saver.list(None)}
    assert names == {stored_thread_name("alice", "notes"), stored_thread_name("bob", "notes")}


async def test_a_call_with_no_thread_leaves_nothing_stored(rig: Rig) -> None:
    rig.script(answer("done"))
    await rig.call(input={"text": "hi"})
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


async def test_unseen_lines_are_written_before_the_input(rig: Rig) -> None:
    model = rig.script(answer("seen"))
    await rig.call(
        input={
            "text": "now",
            "unseen": [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}],
        },
        thread="t",
    )
    roles = [m.type for m in model.sent[0]]
    assert roles[-3:] == ["human", "ai", "human"]


async def test_a_refused_call_writes_no_line(rig: Rig) -> None:
    rig.script()
    with pytest.raises(UnreachedToolError, match=r"^unknown tool: missing$"):
        await rig.call(
            input={"text": "hi", "unseen": [{"role": "user", "content": "x"}]}, thread="t", tools=["missing"]
        )
    assert all(not list(saver.list(None)) for saver in rig.savers.values())


async def test_a_tool_the_model_calls_runs_and_its_value_reaches_the_model(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    model = rig.script(call("clock"), answer("it is noon"))
    assert await rig.call(input={"text": "time?"}, tools=["clock"]) == "it is noon"
    assert model.sent[1][-1].content == "noon"


async def test_a_call_past_its_step_bound_ends_with_step_bound(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    rig.script(call("clock", "c1"), call("clock", "c2"), call("clock", "c3"))
    with pytest.raises(StepBoundReachedError) as raised:
        await rig.call(input={"text": "loop"}, tools=["clock"], max_steps=1)
    assert raised.value.code == "step_bound"


async def test_a_schema_answer_is_validated_and_returned_as_data(rig: Rig) -> None:
    schema: dict[str, Any] = {
        "title": "Reading",
        "type": "object",
        "properties": {"value": {"type": "integer"}},
        "required": ["value"],
    }
    rig.script(call("Reading", value=4))
    assert await rig.call(input={"text": "read"}, response_format=schema) == {"value": 4}


async def test_a_schema_never_answered_ends_with_structured_output_missing(rig: Rig) -> None:
    schema: dict[str, Any] = {"title": "Reading", "type": "object", "properties": {"value": {"type": "integer"}}}
    rig.script(*[answer("no tool") for _ in range(10)])
    with pytest.raises(StructuredOutputSpentError) as raised:
        await rig.call(input={"text": "read"}, response_format=schema)
    assert raised.value.code == "structured_output_missing"


async def test_a_model_request_that_fails_ends_with_provider_error(rig: Rig) -> None:
    rig.script(RuntimeError("the provider is down"))
    with pytest.raises(ProviderRefusalError) as raised:
        await rig.call(input={"text": "hi"})
    assert raised.value.code == "provider_error"
    assert "the provider is down" in raised.value.message


@pytest.mark.parametrize("thread", [None, "notes"])
async def test_an_error_of_the_event_sink_comes_out_of_the_call_which_reports_no_end(
    rig: Rig, thread: str | None
) -> None:
    async def broken(_event: LoopEvent) -> None:
        raise RuntimeError("the sink broke")

    rig.script(answer("hello there"))
    report = CallReport(sink=broken)
    with reporting_call(report), pytest.raises(RuntimeError, match=r"^the sink broke$"):
        await rig.call(input={"text": "hi"}, **({"thread": thread} if thread is not None else {}))
    assert (report.run_id, report.end) == ("run-1", None)


def _failing() -> str:
    raise ToolException("no card was sent")


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_call_that_ends_on_a_stop_tool_answers_nothing(rig: Rig, streamed: bool) -> None:
    rig.tools.add(RigTool(name="send", run=lambda: "sent"))
    model = rig.script(call("send"))
    events: list[LoopEvent] = []

    async def sink(event: LoopEvent) -> None:
        events.append(event)

    report = CallReport(sink=sink if streamed else None)
    with reporting_call(report):
        assert await rig.call(input={"text": "hi"}, tools=["send"], stop_after_tools=["send"]) is None

    assert report.end is not None
    assert (report.end.answer, report.end.pause) == (None, None)
    assert report.end.usage == {"input_tokens": 3, "output_tokens": 2, "cost_usd": None}
    assert len(model.sent) == 1
    assert [event.name for event in events if event.name != "message.delta"] == (
        ["tool.call", "tool.result"] if streamed else []
    )


async def test_a_stop_tool_that_fails_is_answered_by_the_model(rig: Rig) -> None:
    rig.tools.add(RigTool(name="send", run=_failing))
    rig.script(call("send"), answer("it could not be sent"))
    assert await rig.call(input={"text": "hi"}, tools=["send"], stop_after_tools=["send"]) == "it could not be sent"


async def test_the_next_turn_of_a_thread_that_ended_on_a_stop_tool_asks_the_model(rig: Rig) -> None:
    rig.tools.add(RigTool(name="send", run=lambda: "sent"))
    rig.script(call("send"))
    assert await rig.call(input={"text": "hi"}, thread="t", tools=["send"], stop_after_tools=["send"]) is None
    model = rig.script(answer("you are welcome"))
    assert (
        await rig.call(input={"text": "thanks"}, thread="t", tools=["send"], stop_after_tools=["send"])
        == "you are welcome"
    )
    assert [m.type for m in model.sent[0]][-4:] == ["human", "ai", "tool", "human"]
