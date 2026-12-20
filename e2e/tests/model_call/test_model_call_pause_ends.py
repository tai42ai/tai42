"""How a paused model call ends with no answer, and an ask that cannot pause it.

Over ``model_call_stack``: an expiry of a question asked with ``on_expiry="kill"`` fails the run, its failure waiting on
the call's subject; a cancel withdraws the run, its subject left with nothing, the question gone from the inbox, and
the thread's next call reads the question's withdrawn result; an ask whose deadline the thread's store would not outlive
fails the call with its text and leaves no question. None of them asks the model again.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.pending_asks import left_the_inbox, pending_items
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack

from ._model_call_pause_support import ASK, asking, entries_on, outcome_on, paused_on, run_subject
from ._model_call_support import called, refused, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "setting:checkpoint:redis")


@pytest.mark.needs("setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1")
async def test_an_expiry_ends_the_run_failed(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    api = person(stack, uniq)
    subject, thread = run_subject(uniq("expired")), uniq("thread")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "after the expiry"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK], "thread": thread, "subject": subject})
    )
    async with stack.mcp(auth=stack.auth_token) as mcp:
        await mcp.call_tool("e2e_expire_park", {"interaction_id": interaction_id})

    await outcome_on(stack, subject, "failed")
    assert len(llm_stub.requests) == 1
    await called(api, {"input": text_input(uniq("next")), "thread": thread})
    assert tool_messages(sent_messages(llm_stub)) == ["withdrawn: expired"]


async def test_a_cancel_withdraws_the_run_and_the_next_call_reads_the_withdrawn_result(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    subject, thread = run_subject(uniq("cancelled")), uniq("thread")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "after the cancel"}])

    interaction_id = paused_on(
        await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK], "thread": thread, "subject": subject})
    )
    cancelled = await api.post(f"/api/interactions/{interaction_id}/cancel")
    assert cancelled["status"] == "cancelled", cancelled
    await left_the_inbox(api, interaction_id)
    assert await entries_on(model_call_stack, subject) == []
    assert len(llm_stub.requests) == 1

    body = await called(api, {"input": text_input(uniq("next")), "thread": thread})

    assert body["answer"] == "after the cancel"
    assert tool_messages(sent_messages(llm_stub)) == ["withdrawn: cancelled"]


async def test_an_ask_past_the_store_s_retention_fails_the_call_and_leaves_no_question(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    ten_years = 10 * 365 * 24 * 3600
    llm_stub.reset()
    llm_stub.script([asking(uniq("question"), expiry_seconds=ten_years)])

    status, error = await refused(api, {"input": text_input(uniq("ask me")), "tools": [ASK]})

    assert status == 500
    assert error.startswith("the model call failed: parked interaction '"), error
    assert "which exceeds the run's retention horizon" in error, error
    assert await pending_items(api) == []
