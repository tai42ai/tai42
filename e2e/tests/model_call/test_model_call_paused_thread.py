"""A later call on a paused thread: the waiting run ended, out loud, before the call writes anything.

Over ``model_call_stack``: the question is withdrawn with its cause — gone from the inbox, the channel that delivered it
settled, nothing left on the run's subject — and the thread holds the first input, the withdrawn result, the second
input and its answer in that order; of two questions the one answered keeps its answer; a call while the run is being
resumed on the other worker waits and is answered after it; and the thread of the name on another checkpoint provider
is not paused. Over ``model_call_bounds_stack`` the harness holds the step's drive: a call made once the answer was
taken waits, the run's end delivered to its waiter; a takedown that meets the drive waits for its end and keeps the
answer given; and a drive held past the platform's horizon refuses the call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_skeleton.operations.model_call.pause.thread_wait import LATER_CALL_CAUSE

from tai42_e2e.channel_recordings import wait_channel_acts, wait_channel_settle
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import MODEL_CALL_HORIZON_SECONDS
from tai42_e2e.pending_asks import left_the_inbox, pending_ids
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e.tcprelay import TcpRelay
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL

from ._model_call_pause_support import (
    ASK,
    HOLD,
    answer,
    asking,
    asking_call,
    entries_on,
    held,
    held_drive,
    holding,
    paused_on,
    pending_with,
    run_subject,
    taken_from,
)
from ._model_call_support import called, holds, message_text, refused, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs(
    "helper:llm", "probe-tools", "store:redis", "topology:replicas", "setting:checkpoint:redis"
)

_WITHDRAWN = f"withdrawn: {LATER_CALL_CAUSE}"


async def _waiting_call(api: ApiClient, body: dict[str, Any]) -> asyncio.Task[dict[str, Any]]:
    """A call of ``body`` under way, still waiting after two reads of its paused thread."""
    call = asyncio.create_task(called(api, body))
    await asyncio.sleep(2)  # noqa: TID251 — the call reads the paused thread each second; it waits past two reads
    assert not call.done()
    return call


async def test_the_question_is_withdrawn_everywhere_and_the_thread_holds_all_of_it_in_order(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    subject, thread, address = run_subject(uniq("withdrawn")), uniq("thread"), uniq("recipient")
    first, second, third = uniq("first"), uniq("second"), uniq("third")
    arguments = {
        "question": uniq("question"),
        "mode": "async",
        "channel": RECORDING_CHANNEL,
        "recipient": address,
        "expiry_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    llm_stub.reset()
    llm_stub.script(
        [{"tool_call": {"name": "ask", "arguments": arguments}}, {"content": "second answer"}, {"content": "end"}]
    )

    interaction_id = paused_on(
        await called(api, {"input": text_input(first), "tools": ["ask"], "thread": thread, "subject": subject})
    )
    await wait_channel_acts(model_call_stack, address, "deliver")
    await called(api, {"input": text_input(second), "thread": thread})

    await left_the_inbox(api, interaction_id)
    settled = await wait_channel_settle(model_call_stack, address)
    assert (settled["interaction_id"], settled["end"]) == (interaction_id, "withdrawn")
    assert await entries_on(model_call_stack, subject) == []
    await called(api, {"input": text_input(third), "thread": thread})
    spoken = [message for message in sent_messages(llm_stub) if message["role"] in ("user", "tool")]
    assert [message_text(message) for message in spoken] == [first, _WITHDRAWN, second, third]
    assert holds(sent_messages(llm_stub), "second answer")


async def test_of_two_questions_the_answered_one_keeps_its_answer(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, one, two, given = uniq("thread"), uniq("question one"), uniq("question two"), uniq("given")
    llm_stub.reset()
    llm_stub.script([{"tool_calls": [asking_call(one), asking_call(two)]}, {"content": "second answer"}])

    paused_on(await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread}))
    await answer(api, (await pending_with(api, one))["interaction_id"], given)
    await called(api, {"input": text_input(uniq("second")), "thread": thread})

    kept, withdrawn = tool_messages(sent_messages(llm_stub))
    assert given in kept, kept
    assert withdrawn == _WITHDRAWN


async def test_a_call_while_the_run_is_resumed_on_the_other_worker_is_answered_after_it(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    api = person(stack, uniq)
    thread, hold, resumed_end = uniq("thread"), uniq("hold"), uniq("resumed end")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), holding(hold), {"content": resumed_end}, {"content": "second answer"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK, HOLD], "thread": thread})
    )
    await answer(api.at(stack.base_url(stack.port_b)), interaction_id, "go on")
    await held(stack, hold)
    call = await _waiting_call(api, {"input": text_input(uniq("second")), "thread": thread})
    stack.infra.redis.release(hold)

    assert (await call)["answer"] == "second answer"
    assert holds(sent_messages(llm_stub), resumed_end)


async def test_the_thread_of_the_name_on_another_checkpoint_provider_is_not_paused(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, first = uniq("thread"), uniq("first")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "elsewhere"}])

    interaction_id = paused_on(await called(api, {"input": text_input(first), "tools": [ASK], "thread": thread}))
    body = await called(api, {"input": text_input(uniq("second")), "thread": thread, "checkpoint_provider": "memory"})

    assert body["answer"] == "elsewhere"
    assert not holds(sent_messages(llm_stub), first)
    assert interaction_id in await pending_ids(api)
    await api.post(f"/api/interactions/{interaction_id}/cancel")


async def test_a_call_made_once_the_answer_was_taken_waits_for_the_resume(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, _relay = model_call_bounds_stack
    api = person(stack, uniq)
    subject, thread, resumed_end = run_subject(uniq("taken")), uniq("thread"), uniq("resumed end")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": resumed_end}, {"content": "second answer"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread, "subject": subject})
    )
    async with held_drive(stack, interaction_id):
        await answer(api.at(stack.base_url(stack.port_b)), interaction_id, "go on")
        call = await _waiting_call(api, {"input": text_input(uniq("second")), "thread": thread})

    assert (await call)["answer"] == "second answer"
    assert await taken_from(stack, subject) == resumed_end
    assert holds(sent_messages(llm_stub), resumed_end)


async def test_a_takedown_that_meets_a_drive_waits_for_its_end_and_keeps_the_answer_given(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, _relay = model_call_bounds_stack
    api = person(stack, uniq)
    thread, one, two, given = uniq("thread"), uniq("question one"), uniq("question two"), uniq("given")
    llm_stub.reset()
    llm_stub.script([{"tool_calls": [asking_call(one), asking_call(two)]}, {"content": "second answer"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread})
    )
    await answer(api, (await pending_with(api, one))["interaction_id"], given)
    async with held_drive(stack, interaction_id):
        call = await _waiting_call(api, {"input": text_input(uniq("second")), "thread": thread})
        assert len(llm_stub.requests) == 1

    assert (await call)["answer"] == "second answer"
    kept, withdrawn = tool_messages(sent_messages(llm_stub))
    assert given in kept, kept
    assert withdrawn == _WITHDRAWN


async def test_a_drive_held_past_the_horizon_refuses_the_call(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, _relay = model_call_bounds_stack
    api = person(stack, uniq)
    thread = uniq("thread")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "never asked while it waits"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("first")), "tools": [ASK], "thread": thread})
    )
    async with held_drive(stack, interaction_id):
        answered = await refused(api, {"input": text_input(uniq("second")), "thread": thread})

    expected = (
        f"thread {thread} is still busy after {MODEL_CALL_HORIZON_SECONDS} seconds: "
        "its paused run is still being resumed"
    )
    assert answered == (409, expected)
    assert len(llm_stub.requests) == 1
