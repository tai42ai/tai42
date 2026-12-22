"""A model call paused on a saved model call it called, whose own run paused.

Over ``model_call_stack``, the scripted model answering the outer call and the nested one in turn: the nested run's
answer re-enters the outer run as the tool's result, its failure as the tool's error; a later call on the outer thread
withdraws the nested question and reads the call's withdrawn result; a later call on the nested run's own thread ends
the outer run too, nothing left on its subject; and a nested run that resumes and asks again while a call waits on the
outer thread is taken down at the wait's next read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.operations.model_call.pause.thread_wait import LATER_CALL_CAUSE

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.pending_asks import left_the_inbox
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack

from ._model_call_pause_support import (
    ASK,
    HOLD,
    answer,
    asking,
    entries_on,
    held,
    holding,
    paused_on,
    pending_with,
    run_subject,
    taken_from,
)
from ._model_call_support import (
    MODEL_CALL_TOOL,
    called,
    holds,
    registered_preset,
    sent_messages,
    text_input,
    tool_messages,
)

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "setting:checkpoint:redis")


async def _saved_asking_call(api: ApiClient, uniq: Callable[[str], str], **fixed: Any) -> str:
    """A saved model call that can ask, with the call's other ``fixed`` arguments."""
    return await registered_preset(api, uniq("saved_call"), MODEL_CALL_TOOL, {"tools": [ASK, HOLD], **fixed})


def _calling(saved: str, text: str) -> dict[str, Any]:
    """The scripted turn of the outer call that calls ``saved``."""
    return {"tool_call": {"name": saved, "arguments": {"input": text_input(text)}}}


async def test_the_nested_run_s_answer_is_the_outer_call_s_tool_result(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    saved, subject, question = await _saved_asking_call(api, uniq), run_subject(uniq("nested")), uniq("question")
    nested_end = uniq("nested end")
    llm_stub.reset()
    llm_stub.script([_calling(saved, "go"), asking(question), {"content": nested_end}, {"content": "outer end"}])

    paused_on(await called(api, {"input": text_input(uniq("nest")), "tools": [saved], "subject": subject}))
    await answer(api, (await pending_with(api, question))["interaction_id"], "go on")

    assert await taken_from(model_call_stack, subject) == "outer end"
    assert tool_messages(sent_messages(llm_stub)) == [nested_end]


async def test_the_nested_run_s_failure_is_the_outer_call_s_tool_error(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    saved, subject, question = await _saved_asking_call(api, uniq), run_subject(uniq("nested")), uniq("question")
    refusal = uniq("nested refusal")
    llm_stub.reset()
    llm_stub.script(
        [
            _calling(saved, "go"),
            asking(question),
            {"refusal": {"status": 400, "type": "invalid_request_error", "message": refusal}},
            {"content": "outer went on"},
        ]
    )

    paused_on(await called(api, {"input": text_input(uniq("nest")), "tools": [saved], "subject": subject}))
    await answer(api, (await pending_with(api, question))["interaction_id"], "go on")

    assert await taken_from(model_call_stack, subject) == "outer went on"
    (failure,) = tool_messages(sent_messages(llm_stub))
    assert refusal in failure, failure


async def test_a_call_on_the_outer_thread_withdraws_the_nested_question(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    saved, thread, question = await _saved_asking_call(api, uniq), uniq("outer"), uniq("question")
    llm_stub.reset()
    llm_stub.script([_calling(saved, "go"), asking(question), {"content": "second answer"}])

    paused_on(await called(api, {"input": text_input(uniq("nest")), "tools": [saved], "thread": thread}))
    nested_question = (await pending_with(api, question))["interaction_id"]
    body = await called(api, {"input": text_input(uniq("second")), "thread": thread})

    assert body["answer"] == "second answer"
    await left_the_inbox(api, nested_question)
    assert tool_messages(sent_messages(llm_stub)) == [f"withdrawn: {LATER_CALL_CAUSE}"]


async def test_a_call_on_the_nested_thread_ends_the_outer_run_withdrawn(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    outer, nested, question = uniq("outer"), uniq("nested"), uniq("question")
    saved, subject = await _saved_asking_call(api, uniq, thread=nested), run_subject(uniq("nested-waiter"))
    llm_stub.reset()
    llm_stub.script(
        [_calling(saved, "go"), asking(question), {"content": "on the nested thread"}, {"content": "on the outer one"}]
    )

    paused_on(
        await called(api, {"input": text_input(uniq("nest")), "tools": [saved], "thread": outer, "subject": subject})
    )
    await pending_with(api, question)
    body = await called(api, {"input": text_input(uniq("second")), "thread": nested})

    assert body["answer"] == "on the nested thread"
    assert await entries_on(model_call_stack, subject) == []
    await called(api, {"input": text_input(uniq("third")), "thread": outer})
    assert tool_messages(sent_messages(llm_stub)) == [f"withdrawn: {LATER_CALL_CAUSE}"]


async def test_a_nested_run_that_asks_again_while_a_call_waits_is_taken_down(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    api = person(stack, uniq)
    saved, thread, hold = await _saved_asking_call(api, uniq), uniq("outer"), uniq("hold")
    one, two, first = uniq("question one"), uniq("question two"), uniq("first")
    llm_stub.reset()
    llm_stub.script([_calling(saved, "go"), asking(one), holding(hold), asking(two), {"content": "second answer"}])

    paused_on(await called(api, {"input": text_input(first), "tools": [saved], "thread": thread}))
    await answer(api, (await pending_with(api, one))["interaction_id"], "go on")
    await held(stack, hold)
    waiting = asyncio.create_task(called(api, {"input": text_input(uniq("second")), "thread": thread}))
    await asyncio.sleep(2)  # noqa: TID251 — the call reads the paused thread each second; it waits past two reads
    assert not waiting.done()
    stack.infra.redis.release(hold)

    assert (await waiting)["answer"] == "second answer"
    sent = sent_messages(llm_stub)
    assert holds(sent, first)
    assert tool_messages(sent) == [f"withdrawn: {LATER_CALL_CAUSE}"]
