"""A model call's usage read from its result and reported to the dispatch it runs in.

``model_call_usage`` reads a chat message's ``usage_metadata``, else a completion's
``llm_output['token_usage']``; ``DispatchUsageCallbackHandler``, bound on every run config by
``bind_run_trace``, reports each finished call's usage through the contract's dispatch-usage seam.
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, Generation, LLMResult
from tai42_contract.monitoring import TokenUsage
from tai42_contract.tools import collect_dispatch_usage

from tai42_kit.llm.model_call_usage import model_call_usage
from tai42_kit.llm.run_trace import bind_run_trace


def _answers(*usages: dict[str, int]) -> GenericFakeChatModel:
    return GenericFakeChatModel(messages=iter([AIMessage(content="ok", usage_metadata=u) for u in usages]))  # type: ignore[arg-type]


def test_a_chat_message_reports_its_usage_metadata() -> None:
    message = AIMessage(content="hi", usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5})
    result = LLMResult(generations=[[ChatGeneration(message=message)]])
    assert model_call_usage(result) == TokenUsage(input_tokens=3, output_tokens=2, total_tokens=5)


def test_a_completion_reports_its_llm_output_token_usage() -> None:
    result = LLMResult(
        generations=[[Generation(text="hi")]],
        llm_output={"token_usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5}},
    )
    assert model_call_usage(result) == TokenUsage(input_tokens=4, output_tokens=1, total_tokens=5)


def test_a_result_with_no_usage_reports_none() -> None:
    assert model_call_usage(LLMResult(generations=[[Generation(text="hi")]])) is None


async def test_each_model_call_under_a_bound_config_reports_its_usage_to_the_open_dispatch() -> None:
    model = _answers(
        {"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
        {"input_tokens": 6, "output_tokens": 1, "total_tokens": 7},
    )
    config: Any = bind_run_trace(None, None)
    with collect_dispatch_usage() as reported:
        await model.ainvoke("first", config)
        await asyncio.to_thread(model.invoke, "second", config)
    assert reported == [
        TokenUsage(input_tokens=10, output_tokens=4, total_tokens=14),
        TokenUsage(input_tokens=6, output_tokens=1, total_tokens=7),
    ]


async def test_a_model_call_outside_any_dispatch_reports_nowhere() -> None:
    model = _answers({"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})
    config: Any = bind_run_trace(None, None)
    await model.ainvoke("hi", config)
    with collect_dispatch_usage() as reported:
        pass
    assert reported == []
