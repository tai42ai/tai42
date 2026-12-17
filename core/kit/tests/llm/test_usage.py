"""``RunUsageCallbackHandler``: every model response under a run summed, a response it cannot sum a loud end."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage

from tai42_kit.llm.usage import RunUsageCallbackHandler, UsageFiguresMissingError

from ._scripted_chat import ScriptedChatModel, answer


class _OwnCallMiddleware(AgentMiddleware):
    """Makes a model request of its own before each step, as a summarizing middleware does."""

    def __init__(self, model: ScriptedChatModel) -> None:
        super().__init__()
        self.model = model

    async def abefore_model(self, state: Any, runtime: Any) -> None:
        await self.model.ainvoke("summarize")


def _run(loop_model: ScriptedChatModel, side_model: ScriptedChatModel) -> RunUsageCallbackHandler:
    handler = RunUsageCallbackHandler()
    agent = create_agent(loop_model, tools=[], middleware=[_OwnCallMiddleware(side_model)])
    config: Any = {"callbacks": [handler]}
    asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "hi"}]}, config))
    return handler


def test_the_sum_counts_the_loops_responses_and_a_middlewares_own() -> None:
    loop_model = ScriptedChatModel(script=[answer("done", usage=(10, 4))])
    side_model = ScriptedChatModel(script=[answer("short", model_name="side-1", usage=(7, 1))])

    handler = _run(loop_model, side_model)

    assert side_model.sent, "the middleware's own request ran under the run's config"
    assert handler.total() == {"input_tokens": 17, "output_tokens": 5, "total_tokens": 22}


def test_a_response_with_no_usage_is_a_loud_end() -> None:
    loop_model = ScriptedChatModel(script=[answer("done", usage=(10, 4))])
    side_model = ScriptedChatModel(script=[answer("short", usage=None)])

    handler = _run(loop_model, side_model)

    with pytest.raises(UsageFiguresMissingError, match=r"^the model's response carried no usage figures$"):
        handler.total()


def test_a_response_with_no_model_name_is_a_loud_end() -> None:
    loop_model = ScriptedChatModel(script=[answer("done", model_name=None)])
    side_model = ScriptedChatModel(script=[answer("short")])

    handler = _run(loop_model, side_model)

    with pytest.raises(UsageFiguresMissingError, match=r"^the model's response carried no usage figures$"):
        handler.total()


def test_a_run_with_no_model_response_sums_to_zero() -> None:
    assert RunUsageCallbackHandler().total() == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


def test_two_models_are_summed_into_one_total() -> None:
    handler = RunUsageCallbackHandler()
    first = ScriptedChatModel(script=[answer("a", model_name="m-1", usage=(1, 2))])
    second = ScriptedChatModel(script=[answer("b", model_name="m-2", usage=(3, 4))])
    config: Any = {"callbacks": [handler]}

    for model in (first, second):
        reply = model.invoke("q", config)
        assert isinstance(reply, AIMessage)

    assert set(handler.usage_metadata) == {"m-1", "m-2"}
    assert handler.total() == {"input_tokens": 4, "output_tokens": 6, "total_tokens": 10}
