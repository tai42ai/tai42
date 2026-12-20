"""A later call on a paused thread: the waiting run ended, out loud, before the call writes anything.

Over ``model_call_stack``: the question is withdrawn with its cause — gone from the inbox, the channel that delivered it
settled, nothing left on the run's subject — and the thread holds the first input, the withdrawn result, the second
input and its answer in that order; of two questions the one answered keeps its answer; a call while the run is being
resumed on the other worker waits and is answered after it; and the thread of the name on another checkpoint provider
is not paused.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from tai42_e2e.channel_recordings import wait_channel_acts, wait_channel_settle
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.pending_asks import left_the_inbox, pending_ids
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e_fixtures.recording_channel_names import RECORDING_CHANNEL

from ._model_call_pause_support import (
    ASK,
    HOLD,
    WITHDRAWN,
    answer,
    asking,
    asking_call,
    entries_on,
    held,
    holding,
    paused_on,
    pending_with,
    run_subject,
    waiting_call,
)
from ._model_call_support import called, holds, message_text, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs(
    "helper:llm", "probe-tools", "store:redis", "topology:replicas", "setting:checkpoint:redis"
)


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
    assert [message_text(message) for message in spoken] == [first, WITHDRAWN, second, third]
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
    assert withdrawn == WITHDRAWN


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
    call = await waiting_call(api, {"input": text_input(uniq("second")), "thread": thread})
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
