"""An async ``ask`` inside a model call pauses the run, which goes on when the question is answered.

Over ``model_call_stack`` (two replicas on the redis checkpoint store, the pause index on the stack's Redis), the
scripted model calls ``e2e_model_call_async_ask``: the call answers its ``pause`` in the answer's place, its row
``parked``; the answer through the other worker's answer door resumes the run on the ``continuation`` door, a second
row of kind ``model-call`` under the same ``interaction_id``, the answer reaching the model as the tool's result; the
stream's ``result`` carries the pause with no ``message.final`` before it; an expiry at ``on_expiry="resume"``
resumes it; a second call on the paused thread withdraws the question, a later answer refused, and is answered.
Over ``model_call_memory_stack`` the ask is refused with the machinery's text and the call answered.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack

from ._model_call_pause_support import ASK, asking, paused_on, row_with
from ._model_call_support import called, streamed, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "topology:replicas")

#: The park seam's refusal of an async ask no driver can resume: a model call on a store that survives no restart
#: binds none.
_NO_RESUMING_DRIVER = "async ask requires a resuming driver (no resume_continuation_tool is bound)"


@pytest.mark.needs("setting:checkpoint:redis")
async def test_an_async_ask_pauses_the_call_and_its_answer_resumes_it_on_the_other_worker(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    stack = model_call_stack
    api = person(stack, uniq)
    answer = uniq("the answer")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "resumed"}])

    body = await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK], "thread": uniq("thread")})

    interaction_id = paused_on(body)
    parked = await row_with(api, interaction_id, "api:model-call")
    assert (parked["kind"], parked["outcome"], parked["runId"]) == ("model-call", "parked", body["run_id"])
    answered = await api.at(stack.base_url(stack.port_b)).post(
        f"/api/interactions/{interaction_id}/answer", json={"answer": answer}
    )
    assert answered["status"] == "answered", answered
    resumed = await row_with(api, interaction_id, "continuation")
    assert (resumed["kind"], resumed["outcome"]) == ("model-call", "success")
    assert resumed["runId"] != parked["runId"]
    assert (parked["interactionId"], resumed["interactionId"]) == (interaction_id, interaction_id)
    assert len(llm_stub.requests) == 2
    assert any(answer in text for text in tool_messages(llm_stub.requests[1]["messages"]))


@pytest.mark.needs("setting:checkpoint:redis")
async def test_the_stream_s_result_carries_the_pause(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    llm_stub.reset()
    llm_stub.script([asking(uniq("question"))])

    frames = await streamed(api, {"input": text_input(uniq("ask me")), "tools": [ASK]})

    names = [name for name, _ in frames]
    assert names[-1] == "result", names
    assert "message.final" not in names
    interaction_id = paused_on(frames[-1][1])
    await api.post(f"/api/interactions/{interaction_id}/cancel")


@pytest.mark.needs("setting:checkpoint:redis", "setting:INTERACTIONS_EXPIRY_REAPER_INTERVAL_SECONDS=1")
async def test_an_expiry_at_on_expiry_resume_resumes_the_call(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    llm_stub.reset()
    llm_stub.script([asking(uniq("question"), on_expiry="resume"), {"content": "resumed on expiry"}])

    interaction_id = paused_on(await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK]}))
    async with model_call_stack.mcp(auth=model_call_stack.auth_token) as mcp:
        await mcp.call_tool("e2e_expire_park", {"interaction_id": interaction_id})

    resumed = await row_with(api, interaction_id, "continuation")
    assert (resumed["kind"], resumed["outcome"]) == ("model-call", "success")


@pytest.mark.needs("setting:checkpoint:redis")
async def test_a_second_call_on_a_paused_thread_withdraws_the_question_and_is_answered(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    thread, first = uniq("thread"), uniq("first")
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "answered after the withdrawal"}])

    interaction_id = paused_on(await called(api, {"input": text_input(first), "tools": [ASK], "thread": thread}))
    second = await called(api, {"input": text_input(uniq("second")), "tools": [ASK], "thread": thread})

    assert second["answer"] == "answered after the withdrawal"
    late = await api.request_raw("POST", f"/api/interactions/{interaction_id}/answer", json={"answer": "late"})
    assert late.status_code == 409, late.text
    assert late.json()["error"].startswith(f"ask {interaction_id} was withdrawn ("), late.text
    assert any(first in str(message.get("content")) for message in llm_stub.requests[1]["messages"])


async def test_on_the_memory_store_an_async_ask_is_refused_and_the_call_answered(
    model_call_memory_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_memory_stack, uniq)
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), {"content": "answered without a pause"}])

    body = await called(api, {"input": text_input(uniq("ask me")), "tools": [ASK]})

    assert body["answer"] == "answered without a pause"
    (refusal,) = tool_messages(llm_stub.requests[1]["messages"])
    assert _NO_RESUMING_DRIVER in refusal, refusal
