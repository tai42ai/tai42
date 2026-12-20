"""How a paused model call goes on and where its end goes.

Over ``model_call_stack``: two asks of one step resume the run once, after the second answer; an ask to the caller is
answered by a run on the call's subject through ``resume_parked``; a resume runs as the account the run paused as,
whoever answered; the end of a run started on a ``subject`` waits there until a visit takes it; a second answer is
refused and runs nothing. A pause outlives a sweep that meets its thread marked finished past its retention. Over
``model_call_bounds_stack`` an answer redelivered while its run drives runs nothing twice.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from tai42_skeleton.operations.model_call.names import stored_thread_name

from tai42_e2e.checkpoint_store import opened_checkpoint_store
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.probe_records import decoded_records
from tai42_e2e.session_setup import account, person, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tcprelay import TcpRelay

from ._model_call_pause_support import (
    ASK,
    HOLD,
    answer,
    asking,
    asking_call,
    entries_on,
    held,
    holding,
    paused_on,
    pending_with,
    ran_on,
    row_with,
    run_subject,
    taken_from,
)
from ._model_call_support import called, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "setting:checkpoint:redis")


async def test_two_asks_of_one_step_resume_the_run_once_after_the_second(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    subject = run_subject(uniq("two-asks"))
    one, two = uniq("question one"), uniq("question two")
    llm_stub.reset()
    llm_stub.script([{"tool_calls": [asking_call(one), asking_call(two)]}, {"content": "both answered"}])

    paused_on(await called(api, {"input": text_input(uniq("ask twice")), "tools": [ASK], "subject": subject}))
    first, second = await pending_with(api, one), await pending_with(api, two)
    await answer(api, first["interaction_id"], "answer one")
    still_asking = [entry["id"] for entry in await entries_on(model_call_stack, subject) if entry["status"] == "asking"]
    assert still_asking == [second["interaction_id"]]
    assert len(llm_stub.requests) == 1
    await answer(api, second["interaction_id"], "answer two")

    assert await taken_from(model_call_stack, subject) == "both answered"
    assert len(llm_stub.requests) == 2
    told = tool_messages(sent_messages(llm_stub))
    assert ["answer one" in told[0], "answer two" in told[1]] == [True, True], told


async def test_an_ask_to_the_caller_is_answered_through_resume_parked(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    subject, question = run_subject(uniq("caller-ask")), uniq("which one")
    arguments = {
        "question": question,
        "to": "caller",
        "mode": "async",
        "expiry_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "ask", "arguments": arguments}}, {"content": "resumed by the caller"}])

    body = await called(api, {"input": text_input(uniq("ask me")), "tools": ["ask"], "subject": subject})
    assert body["pause"]["kind"] == "asks", body
    (asked,) = body["pause"]["asks"]
    outcome = await ran_on(
        model_call_stack, subject, "resume_parked", {"interaction_id": asked["id"], "payload": "the caller's answer"}
    )

    assert (outcome["action"], outcome["kind"], outcome["result"]) == ("resumed", "result", "resumed by the caller")
    assert "the caller's answer" in tool_messages(sent_messages(llm_stub))[0]


async def test_a_resume_runs_as_the_account_that_paused_whoever_answered(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    _, asker = await account(stack, uniq, role="admin")
    one, two = uniq("question one"), uniq("question two")
    llm_stub.reset()
    llm_stub.script([asking(one), asking(two)])

    first = paused_on(await called(asker, {"input": text_input(uniq("ask twice")), "tools": [ASK]}))
    await answer(stack.api(), first, "from another administrator")
    second = (await pending_with(asker, two))["interaction_id"]

    (asked,) = decoded_records(stack, f"model_call_async_ask:{first}")
    (asked_again,) = decoded_records(stack, f"model_call_async_ask:{second}")
    assert asked_again["stored_identity"] == asked["stored_identity"]
    await asker.post(f"/api/interactions/{second}/cancel")


async def test_the_end_waits_on_the_subject_until_it_is_taken_and_a_second_answer_runs_nothing(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    subject = run_subject(uniq("taken"))
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "the end"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK], "subject": subject})
    )
    await answer(api, interaction_id, "go on")

    assert await taken_from(model_call_stack, subject) == "the end"
    assert await entries_on(model_call_stack, subject) == []
    again = await api.request_raw("POST", f"/api/interactions/{interaction_id}/answer", json={"answer": "again"})
    assert (again.status_code, again.json()["error"]) == (409, "Interaction already answered")
    assert len(llm_stub.requests) == 2


async def test_a_pause_outlives_a_sweep(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    thread = uniq("thread")
    stored = stored_thread_name(key.owner_id, thread)
    store = stack.resources.checkpoint_redis_url
    assert store is not None
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "after the sweep"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK], "thread": thread})
    )
    async with opened_checkpoint_store("redis", store) as (_saver, ledger, _resource):
        await ledger.mark([stored], datetime.now(UTC) - timedelta(days=365))
    swept = await stack.api().post("/api/checkpoints/sweep", json={})
    assert stored in swept["spared"], swept
    await answer(api, interaction_id, "still here")

    resumed = await row_with(api, interaction_id, "continuation")
    assert (resumed["kind"], resumed["outcome"]) == ("model-call", "success")
    assert "still here" in tool_messages(sent_messages(llm_stub))[0]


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

    assert (await row_with(api, interaction_id, "continuation"))["outcome"] == "success"
    assert len(decoded_records(stack, hold)) == 1
    assert len(llm_stub.requests) == 3
