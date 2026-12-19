"""A model call's ``thread``: the conversation it continues and adds to, its principal's alone.

Over ``model_call_stack`` (two replicas on the redis checkpoint store): a second call on a ``thread``, on the other
worker, sends the model the first's input and answer, and a call with no ``thread`` sends neither; two principals
naming one ``thread`` each hold their own conversation; the ``unseen`` lines reach the model before the input, in
the order handed; a refused call on a thread writes nothing into it.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import person
from tai42_e2e.stack import TaiStack

from ._model_call_support import SCRIPTED_MODEL, called, holds, message_text, refused, sent_messages, text_input

pytestmark = [SCRIPTED_MODEL, pytest.mark.needs("helper:llm", "topology:replicas", "setting:checkpoint:redis")]


async def test_a_second_call_on_a_thread_continues_it_on_the_other_worker(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    api = person(stack, uniq)
    thread = uniq("thread")
    first, first_answer, second = uniq("first"), uniq("first-answer"), uniq("second")
    llm_stub.reset()
    llm_stub.script([{"content": first_answer}, {"content": "continued"}, {"content": "alone"}])

    await called(api, {"input": text_input(first), "thread": thread})
    await called(api.at(stack.base_url(stack.port_b)), {"input": text_input(second), "thread": thread})
    await called(api, {"input": text_input(uniq("third"))})

    continued = sent_messages(llm_stub, 1)
    assert [message_text(message) for message in continued if message["role"] != "system"] == [
        first,
        first_answer,
        second,
    ]
    assert not holds(sent_messages(llm_stub, 2), first)
    assert not holds(sent_messages(llm_stub, 2), first_answer)


async def test_two_principals_naming_one_thread_each_hold_their_own_conversation(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    one, other = person(model_call_stack, uniq), person(model_call_stack, uniq)
    thread = uniq("shared-name")
    mine, theirs = uniq("mine"), uniq("theirs")
    llm_stub.reset()
    llm_stub.script([{"content": "a"}, {"content": "b"}, {"content": "c"}])

    await called(one, {"input": text_input(mine), "thread": thread})
    await called(other, {"input": text_input(theirs), "thread": thread})
    await called(one, {"input": text_input(uniq("again")), "thread": thread})

    assert not holds(sent_messages(llm_stub, 1), mine)
    assert holds(sent_messages(llm_stub, 2), mine)
    assert not holds(sent_messages(llm_stub, 2), theirs)


async def test_unseen_lines_reach_the_model_before_the_input_in_the_order_handed(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    said, replied, asked = uniq("said"), uniq("replied"), uniq("asked")
    llm_stub.reset()
    llm_stub.script([{"content": "caught up"}])

    await called(
        api,
        {
            "input": {
                "text": asked,
                "unseen": [{"role": "user", "content": said}, {"role": "assistant", "content": replied}],
            },
            "thread": uniq("thread"),
        },
    )

    sent = [(message["role"], message_text(message)) for message in sent_messages(llm_stub)]
    assert [line for line in sent if line[0] != "system"] == [("user", said), ("assistant", replied), ("user", asked)]


async def test_a_refused_call_on_a_thread_writes_nothing_into_it(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, refused_text = uniq("thread"), uniq("never-written")
    llm_stub.reset()
    llm_stub.script([{"content": "fresh"}])

    status, _ = await refused(
        api,
        {"input": {"text": refused_text, "unseen": [{"role": "system", "content": "x"}]}, "thread": thread},
    )
    assert status == 400
    await called(api, {"input": text_input(uniq("next")), "thread": thread})

    (request,) = llm_stub.requests
    assert not holds(request["messages"], refused_text)
