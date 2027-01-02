"""EmptyAnswerMiddleware: an answer that says nothing is left out of the outgoing request; the thread keeps it."""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage

from tai42_kit.llm.middleware.empty_answer import EmptyAnswerMiddleware, without_empty_answers

from .model_requests import async_capturing_handler, model_request


@pytest.mark.parametrize("content", ["", []], ids=["an empty text", "no block"])
def test_an_answer_with_no_content_and_no_call_is_left_out(content: str | list[Any]) -> None:
    first, second = HumanMessage("first"), HumanMessage("second")

    assert without_empty_answers([first, AIMessage(content=content), second]) == [first, second]


@pytest.mark.parametrize(
    "calls",
    [
        {"tool_calls": [{"name": "lookup", "args": {}, "id": "c1", "type": "tool_call"}]},
        {
            "invalid_tool_calls": [
                {"name": "lookup", "args": "{bad", "id": "c1", "error": "bad json", "type": "invalid_tool_call"}
            ]
        },
    ],
    ids=["a call", "a call that did not parse"],
)
def test_an_answer_that_calls_a_tool_with_no_content_stays(calls: dict[str, Any]) -> None:
    assert without_empty_answers([HumanMessage("hi"), AIMessage(content="", **calls)]) is None


def test_messages_with_no_such_answer_are_sent_unchanged() -> None:
    messages: list[AnyMessage] = [HumanMessage(""), AIMessage("there")]

    assert without_empty_answers(messages) is None
    assert messages == [HumanMessage(""), AIMessage("there")]


async def test_awrap_model_call_leaves_the_requests_messages_alone() -> None:
    first, empty, second = HumanMessage("first"), AIMessage(""), HumanMessage("second")
    request = model_request([first, empty, second])
    seen: list[list[AnyMessage]] = []

    await EmptyAnswerMiddleware().awrap_model_call(request, async_capturing_handler(seen))

    assert seen == [[first, second]]
    assert request.messages == [first, empty, second]
