"""A model call whose context overflow summarizes the thread: the summary's own model request is the call's.

Over ``model_call_summary_stack``: a thread past the trigger has its earlier messages summarized by a request of its
own before the answer's, which is sent the summary in their place, and the call's ``usage`` is the two requests'
figures summed.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import person
from tai42_e2e.stack import TaiStack

from ._model_call_support import called, holds, sent_messages, text_input

pytestmark = pytest.mark.needs("helper:llm", "store:redis", "setting:checkpoint:redis")

#: Words that take a message alone past the stack's summarization trigger.
_PAST_THE_TRIGGER = " and so on" * 100


async def test_usage_is_the_sum_of_the_summary_s_request_and_the_answer_s(
    model_call_summary_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_summary_stack, uniq)
    thread, first, second, summary = uniq("thread"), uniq("first"), uniq("second"), uniq("summary")
    llm_stub.reset()
    llm_stub.script(
        [
            {"content": "noted", "usage": {"input_tokens": 1, "output_tokens": 1}},
            {"content": summary, "usage": {"input_tokens": 31, "output_tokens": 5}},
            {"content": "continued", "usage": {"input_tokens": 11, "output_tokens": 7}},
        ]
    )

    await called(api, {"input": text_input(first + _PAST_THE_TRIGGER), "thread": thread})
    body = await called(api, {"input": text_input(second), "thread": thread})

    assert len(llm_stub.requests) == 3
    assert holds(sent_messages(llm_stub, 1), first)
    assert not holds(sent_messages(llm_stub, 1), second)
    assert holds(sent_messages(llm_stub, 2), summary)
    assert holds(sent_messages(llm_stub, 2), second)
    assert not holds(sent_messages(llm_stub, 2), first)
    assert body["answer"] == "continued"
    assert (body["usage"]["input_tokens"], body["usage"]["output_tokens"]) == (42, 12)
