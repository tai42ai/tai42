"""The loop that ends after the tools its caller named: which steps end it, and what the next drive then does."""

from __future__ import annotations

from typing import Any

import pytest
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.model_profile import ModelProfile
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import interrupt
from tai42_contract.tools import ClientToolError

from tai42_kit.llm.loop import LoopThread, ModelLoop, build_model_loop
from tai42_kit.llm.platform_tools import platform_tool_handle

from ._scripted_chat import ScriptedChatModel, answer

_PROFILE: ModelProfile = {}
_PAUSED = "paused"


async def _run_tool(name: str, arguments: dict[str, Any]) -> str:
    """Each tool answers its ``says``; ``fail`` is refused."""
    if arguments["says"] == "fail":
        raise ClientToolError(name, "refused")
    return arguments["says"]


def _step(*calls: tuple[str, str], broken: bool = False) -> AIMessage:
    return answer(
        "words beside the call",
        tool_calls=[
            {"name": name, "args": {"says": says}, "id": f"{name}-{index}-{says}", "type": "tool_call"}
            for index, (name, says) in enumerate(calls)
        ],
        invalid_tool_calls=[
            {"name": "show", "args": '{"says', "id": "broken", "error": None, "type": "invalid_tool_call"}
        ]
        if broken
        else None,
    )


def _model(*script: AIMessage) -> ScriptedChatModel:
    return ScriptedChatModel(script=list(script), profile=_PROFILE)


async def _loop(model: ScriptedChatModel, thread: LoopThread | None = None, **options: Any) -> ModelLoop:
    names = ("show", "send", "lookup")
    tools = [platform_tool_handle(name, f"The {name} tool.", _run_tool, {"type": "object"}) for name in names]
    options.setdefault("max_steps", 5)
    return await build_model_loop(
        model, "openai", tools=tools, instructions="Be brief.", thread=thread, stop_after=["show", "send"], **options
    )


@pytest.mark.parametrize("calls", [[("show", "ok")], [("show", "ok"), ("send", "ok")]], ids=["one", "two"])
@pytest.mark.parametrize("max_steps", [1, 5])
async def test_a_step_of_stop_tools_that_all_answered_ends_the_run_with_no_request(
    calls: list[tuple[str, str]], max_steps: int
) -> None:
    model = _model(_step(*calls))
    loop = await _loop(model, max_steps=max_steps)

    state = await loop.run([HumanMessage("go")])

    assert [message.text for message in state["messages"][-len(calls) :]] == ["ok"] * len(calls)
    assert isinstance(state["messages"][-1], ToolMessage)
    assert len(model.sent) == 1
    assert loop.requests_made == 1


@pytest.mark.parametrize(
    "step",
    [
        _step(("show", "fail")),
        _step(("show", "ok"), ("send", "fail")),
        _step(("show", "ok"), ("lookup", "ok")),
        _step(("lookup", "ok")),
        _step(("show", "ok"), broken=True),
    ],
    ids=["an error", "one error of two", "a mixed step", "another tool", "a call that did not parse"],
)
async def test_any_other_step_is_answered_by_the_model(step: AIMessage) -> None:
    model = _model(step, answer("the answer"))

    state = await (await _loop(model)).run([HumanMessage("go")])

    assert state["messages"][-1].text == "the answer"
    assert len(model.sent) == 2


async def test_the_streamed_run_ends_with_the_tools_result_and_no_final() -> None:
    loop = await _loop(_model(_step(("show", "ok"))))

    events = [event async for event in loop.stream([HumanMessage("go")])]

    assert [event.name for event in events] == ["message.delta", "tool.call", "tool.result"]


async def test_the_next_turn_of_the_thread_asks_the_model() -> None:
    thread = LoopThread(InMemorySaver(), "t-1")
    await (await _loop(_model(_step(("show", "ok"))), thread)).run([HumanMessage("go")])
    model = _model(answer("the answer"))

    state = await (await _loop(model, thread)).run([HumanMessage("and now?")])

    assert state["messages"][-1].text == "the answer"
    assert [message.type for message in model.sent[0]] == ["system", "human", "ai", "tool", "human"]


class _PausesOnAResult(AgentMiddleware):
    """Interrupts where the last tool result asks to, and puts the answer in its place."""

    async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        last = state["messages"][-1]
        if not isinstance(last, ToolMessage) or last.content != _PAUSED:
            return None
        given = interrupt("a question")
        return {"messages": [last.model_copy(update=given)]}


@pytest.mark.parametrize(
    ("given", "ended_on"),
    [
        ({"content": "yes", "status": "success"}, "yes"),
        ({"content": "no", "status": "error"}, "the answer"),
    ],
    ids=["ok", "error"],
)
async def test_a_stop_tool_a_callers_middleware_pauses_on_is_judged_by_its_answer(
    given: dict[str, str], ended_on: str
) -> None:
    thread = LoopThread(InMemorySaver(), "t-1")
    paused = await _loop(_model(_step(("show", _PAUSED))), thread, middlewares=[_PausesOnAResult()])
    state = await paused.run([HumanMessage("go")])
    assert [one.value for one in state["__interrupt__"]] == ["a question"]

    model = _model(answer("the answer"))
    resumed = await _loop(model, thread, middlewares=[_PausesOnAResult()])
    state = await resumed.run(resume=given)

    assert state["messages"][-1].text == ended_on
    assert len(model.sent) == (given["status"] == "error")
