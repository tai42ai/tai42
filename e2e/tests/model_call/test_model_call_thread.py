"""A model call's ``thread``: the conversation it continues and adds to, its principal's alone.

Over ``model_call_stack`` (two replicas on the redis checkpoint store): a second call on a ``thread``, on the other
worker, sends the model the first's input and answer, and a call with no ``thread`` sends neither; one made while the
first still runs waits for its end and follows it, its answer after the first's in the thread; two principals
naming one ``thread`` each hold their own conversation; the ``unseen`` lines reach the model before the input, in
the order handed, a ``user`` line's image as a content block of its message and an ``assistant`` line's file named in
its text; where the provider refuses the request that held them, the input leaves the thread and the lines stay, each
file named in its line's text; a refused call on a thread writes nothing into it; a call
stopped inside a tool is answered for in the next call as interrupted; a ``checkpoint`` of an earlier call is continued
with what followed it gone; and ``checkpoint_provider`` names another store, whose thread of the name is its own.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from tai42_kit.llm.loop import INTERRUPTED_TOOL_RESULT
from tai42_skeleton.operations.model_call.names import stored_thread_name

from tai42_e2e.channel_stubs import TINY_PNG
from tai42_e2e.checkpoint_store import opened_checkpoint_store, thread_config
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.media_uploads import uploaded_media
from tai42_e2e.session_setup import person, person_key
from tai42_e2e.stack import TaiStack

from ._model_call_pause_support import HOLD, held, holding
from ._model_call_support import (
    called,
    ended_row,
    holds,
    image_urls,
    left_at,
    message_text,
    new_ended_row,
    refused,
    seen_runs,
    sent_messages,
    text_input,
    tool_messages,
)

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "topology:replicas", "setting:checkpoint:redis")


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


async def test_two_calls_at_once_on_a_thread_run_one_after_the_other(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    api = person(stack, uniq)
    thread, hold = uniq("thread"), uniq("hold")
    first, first_answer = uniq("first"), uniq("one-answer")
    second, second_answer = uniq("second"), uniq("two-answer")
    third = uniq("third")
    llm_stub.reset()
    llm_stub.script([holding(hold), {"content": first_answer}, {"content": second_answer}, {"content": "read back"}])

    running = asyncio.create_task(called(api, {"input": text_input(first), "tools": [HOLD], "thread": thread}))
    await held(stack, hold)
    other = api.at(stack.base_url(stack.port_b))
    waiting = asyncio.create_task(called(other, {"input": text_input(second), "thread": thread}))
    await asyncio.sleep(2)  # noqa: TID251 — the second call reaches the thread the first one holds
    assert not waiting.done()
    assert len(llm_stub.requests) == 1
    stack.infra.redis.release(hold)

    assert (await running)["answer"] == first_answer
    assert (await waiting)["answer"] == second_answer
    await called(api, {"input": text_input(third), "thread": thread})
    lines = [message_text(message) for message in sent_messages(llm_stub) if message["role"] in ("user", "assistant")]
    assert [line for line in lines if line] == [first, first_answer, second, second_answer, third]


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


async def test_the_lines_files_reach_the_model_and_stay_in_words_after_the_provider_refuses_the_request(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, said, replied, asked = uniq("thread"), uniq("said"), uniq("replied"), uniq("asked")
    theirs = await uploaded_media(api, "theirs.png", "image/png", TINY_PNG)
    ours = await uploaded_media(api, "ours.png", "image/png", TINY_PNG)
    unseen = [
        {"role": "user", "content": said, "attachments": [theirs]},
        {"role": "assistant", "content": replied, "attachments": [ours]},
    ]
    named = f"{replied}\nAttached file: {ours} (image/png)"
    llm_stub.reset()
    llm_stub.script(
        [
            {"refusal": {"status": 400, "type": "invalid_request_error", "message": "no"}},
            {"content": "recovered"},
        ]
    )

    status, _ = await refused(api, {"input": {"text": asked, "unseen": unseen}, "thread": thread})
    assert status == 502
    again = uniq("again")
    await called(api, {"input": text_input(again), "thread": thread})

    in_words = f"{said}\nAttached file: {theirs} (image/png)"
    for index, expected, images in (
        (0, [("user", said), ("assistant", named), ("user", asked)], [1, 0, 0]),
        (1, [("user", in_words), ("assistant", named), ("user", again)], [0, 0, 0]),
    ):
        spoken = [message for message in sent_messages(llm_stub, index) if message["role"] != "system"]
        assert [(message["role"], message_text(message)) for message in spoken] == expected
        assert [len(image_urls(message)) for message in spoken] == images


async def test_a_call_stopped_inside_a_tool_is_answered_as_interrupted_in_the_next_call(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, cut = uniq("thread"), uniq("cut off")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script(
        [{"tool_call": {"name": "e2e_sleep", "arguments": {"seconds": 5}}}, {"content": "answered after the cut"}]
    )

    await left_at(api, {"input": text_input(cut), "tools": ["e2e_sleep"], "thread": thread}, "tool.call")
    assert (await new_ended_row(api, seen, "api:model-call"))["outcome"] == "aborted"
    body = await called(api, {"input": text_input(uniq("next")), "tools": ["e2e_sleep"], "thread": thread})

    assert body["answer"] == "answered after the cut"
    sent = sent_messages(llm_stub)
    assert holds(sent, cut)
    assert tool_messages(sent) == [INTERRUPTED_TOOL_RESULT]


async def test_a_checkpoint_of_an_earlier_call_is_continued_with_what_followed_it_gone(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    thread = uniq("thread")
    first, followed, branched, after = uniq("first"), uniq("followed"), uniq("branched"), uniq("after")
    llm_stub.reset()
    llm_stub.script([{"content": f"answer {index}"} for index in range(4)])
    store = model_call_stack.resources.checkpoint_redis_url
    assert store is not None

    await ended_row(api, (await called(api, {"input": text_input(first), "thread": thread}))["run_id"])
    async with opened_checkpoint_store("redis", store) as (saver, _ledger, _resource):
        latest = await saver.aget_tuple(thread_config(stored_thread_name(key.owner_id, thread)))
    assert latest is not None
    checkpoint = latest.config["configurable"]["checkpoint_id"]
    await called(api, {"input": text_input(followed), "thread": thread})
    await called(api, {"input": text_input(branched), "thread": thread, "checkpoint": checkpoint})
    await called(api, {"input": text_input(after), "thread": thread})

    for index, said in ((2, [first, branched]), (3, [first, branched, after])):
        users = [message_text(message) for message in sent_messages(llm_stub, index) if message["role"] == "user"]
        assert users == said


async def test_a_thread_on_another_checkpoint_provider_is_its_own(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread = uniq("thread")
    deployed, elsewhere = uniq("on the deployment's store"), uniq("on the memory store")
    llm_stub.reset()
    llm_stub.script([{"content": f"answer {index}"} for index in range(3)])

    await called(api, {"input": text_input(deployed), "thread": thread})
    on_memory = {"thread": thread, "checkpoint_provider": "memory"}
    await called(api, {"input": text_input(elsewhere), **on_memory})
    await called(api, {"input": text_input(uniq("again")), **on_memory})

    assert not holds(sent_messages(llm_stub, 1), deployed)
    assert holds(sent_messages(llm_stub, 2), elsewhere)
    assert not holds(sent_messages(llm_stub, 2), deployed)
