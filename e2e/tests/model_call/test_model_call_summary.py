"""A model call whose context overflow summarizes the thread: the summary's own model request is the call's.

Over ``model_call_summary_stack``: a thread past the trigger has its earlier messages summarized by a request of its
own before the answer's, which is sent the summary in their place, and the call's ``usage`` is the two requests'
figures summed. The stack names a model of its own for the summary: the summary's request names it, the answer's
the chat's. A call with its own summarization trigger and model is summarized by them, below the stack's trigger.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import MODEL_CALL_SUMMARY_MODEL
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack

from ._model_call_support import called, holds, sent_messages, text_input

pytestmark = pytest.mark.needs("helper:llm", "store:redis", "setting:checkpoint:redis")

#: Words that take a message alone past the stack's summarization trigger.
_PAST_THE_TRIGGER = " and so on" * 100

#: A trigger of the call's own that a few short messages pass, far below the stack's.
_OWN_TRIGGER_TOKENS = 10

#: A summary model of the call's own, none the stack names.
_OWN_SUMMARY_MODEL = "e2e-own-summary"


def _asked_models(llm_stub: LlmStub) -> list[str]:
    """The model each request the scripted stub recorded names, in order."""
    return [request["model"] for request in llm_stub.requests]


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

    noted, summarized, continued = _asked_models(llm_stub)
    assert summarized == MODEL_CALL_SUMMARY_MODEL != continued
    assert noted == continued
    assert holds(sent_messages(llm_stub, 1), first)
    assert not holds(sent_messages(llm_stub, 1), second)
    assert holds(sent_messages(llm_stub, 2), summary)
    assert holds(sent_messages(llm_stub, 2), second)
    assert not holds(sent_messages(llm_stub, 2), first)
    assert body["answer"] == "continued"
    assert (body["usage"]["input_tokens"], body["usage"]["output_tokens"]) == (42, 12)


async def test_a_call_s_own_trigger_and_model_summarize_a_thread_the_stack_s_leaves_whole(
    model_call_summary_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_summary_stack, uniq)
    thread, first, second, third, summary = (uniq(name) for name in ("thread", "first", "second", "third", "summary"))
    llm_stub.reset()
    llm_stub.script([{"content": text} for text in ("noted", "noted again", summary, "continued")])

    await called(api, {"input": text_input(first), "thread": thread})
    await called(api, {"input": text_input(second), "thread": thread})
    assert len(llm_stub.requests) == 2
    assert holds(sent_messages(llm_stub, 1), first)
    own = {"summarization": {"trigger_tokens": _OWN_TRIGGER_TOKENS, "model": _OWN_SUMMARY_MODEL}}
    body = await called(api, {"input": text_input(third), "thread": thread, "context_overflow": own})

    _, noted, summarized, continued = _asked_models(llm_stub)
    assert summarized == _OWN_SUMMARY_MODEL
    assert noted == continued != MODEL_CALL_SUMMARY_MODEL
    assert holds(sent_messages(llm_stub, 2), first)
    assert not holds(sent_messages(llm_stub, 2), third)
    assert holds(sent_messages(llm_stub, 3), summary)
    assert holds(sent_messages(llm_stub, 3), third)
    assert not holds(sent_messages(llm_stub, 3), first)
    assert body["answer"] == "continued"
