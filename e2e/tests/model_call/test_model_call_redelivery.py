"""What reaches a paused step while it is driven is tried again until the drive ends, within the platform's horizon.

Over ``model_call_bounds_stack``, whose redelivery delay and horizon are short: an answer redelivered while its run
drives runs nothing twice and leaves a ``parked`` row per attempt; a call made once the answer was taken waits, the
run's end delivered to its waiter; a takedown that meets the drive waits for its end and keeps the answer given; and a
drive held past the horizon refuses the call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.manifests import MODEL_CALL_HORIZON_SECONDS
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e.tcprelay import TcpRelay

from ._model_call_pause_support import (
    ASK,
    HOLD,
    WITHDRAWN,
    answer,
    asking,
    asking_call,
    held,
    held_drive,
    holding,
    paused_on,
    pending_with,
    rows_once_succeeded,
    run_subject,
    taken_from,
    waiting_call,
)
from ._model_call_support import called, holds, refused, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "setting:checkpoint:redis")


async def test_an_answer_redelivered_while_its_run_drives_runs_nothing_twice(
    model_call_bounds_stack: tuple[TaiStack, TcpRelay], llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack, _relay = model_call_bounds_stack
    api = person(stack, uniq)
    hold = uniq("hold")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), holding(hold), {"content": "once"}])

    interaction_id = paused_on(await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK, HOLD]}))
    await answer(api, interaction_id, "go on")
    await held(stack, hold)
    await asyncio.sleep(4)  # noqa: TID251 — past the first redeliveries of the answer, one second and up apart
    stack.infra.redis.release(hold)

    rows = await rows_once_succeeded(api, interaction_id, "continuation")
    outcomes = sorted(row["outcome"] for row in rows)
    # The resume that drove the run ended it; each attempt its live drive turned away ended nothing.
    assert len(outcomes) > 1, rows
    assert outcomes == ["parked"] * (len(outcomes) - 1) + ["success"], rows
    assert len(decoded_records(stack, hold)) == 1
    assert len(llm_stub.requests) == 3


@pytest.mark.needs("topology:replicas")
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
        call = await waiting_call(api, {"input": text_input(uniq("second")), "thread": thread})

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
        call = await waiting_call(api, {"input": text_input(uniq("second")), "thread": thread})
        assert len(llm_stub.requests) == 1

    assert (await call)["answer"] == "second answer"
    kept, withdrawn = tool_messages(sent_messages(llm_stub))
    assert given in kept, kept
    assert withdrawn == WITHDRAWN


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
