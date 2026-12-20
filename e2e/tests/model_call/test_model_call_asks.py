"""Questions inside a model call, and a model call inside and over a session.

Over ``model_call_stack``: a sync ``ask`` the scripted model calls waits for its answer on the answer door and the
call answers over it; ``connection_request`` outside a session is refused with its text, the loop going on; a model
call a fake-kind session's turn calls through its bridge asks asynchronously and the question waits as the
session's, its answer ending the bridge call with the model's answer; and model calls on one thread drive a
fake-kind session through ``session_input``, ``session_wait`` and ``interaction_answer``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_log import turn_reply
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

from ._model_call_pause_support import pending_with
from ._model_call_support import MODEL_CALL_TOOL, called, last_tool_message, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")

_NO_SESSION_REFUSAL = "connection_request is a session tool: it asks the session's owner, and there is no session here"


async def test_a_sync_ask_is_answered_on_the_answer_door_and_the_call_answers_over_it(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    question, answer = uniq("which colour"), uniq("blue")
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "ask", "arguments": {"question": question}}}, {"content": "told"}])

    call = asyncio.create_task(called(api, {"input": text_input(uniq("ask me")), "tools": ["ask"]}))
    item = await pending_with(api, question)
    await api.post(f"/api/interactions/{item['interaction_id']}/answer", json={"answer": answer})
    body = await call

    assert body["answer"] == "told"
    assert answer in tool_messages(sent_messages(llm_stub))[0]


async def test_connection_request_outside_a_session_is_refused_with_its_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script(
        [{"tool_call": {"name": "connection_request", "arguments": {"connector_id": "any"}}}, {"content": "went on"}]
    )

    body = await called(
        person(model_call_stack, uniq), {"input": text_input(uniq("connect")), "tools": ["connection_request"]}
    )

    assert body["answer"] == "went on"
    assert _NO_SESSION_REFUSAL in tool_messages(sent_messages(llm_stub))[0]


async def test_a_model_call_in_a_session_s_bridge_call_asks_as_the_session(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    question, answer, final = uniq("nested question"), uniq("nested answer"), uniq("nested final")
    arguments = {"input": {"text": uniq("ask inside")}, "tools": ["e2e_model_call_async_ask"]}
    agent = await template(
        api, uniq, tools=[MODEL_CALL_TOOL], kind_settings={"call_tool": MODEL_CALL_TOOL, "call_arguments": arguments}
    )
    session_id = await opened(api, agent)
    llm_stub.reset()
    llm_stub.script(
        [
            {
                "tool_call": {
                    "name": "e2e_model_call_async_ask",
                    "arguments": {"question": question, "expiry_seconds": 3600},
                }
            },
            {"content": final},
        ]
    )

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "call"})
    item = await pending_with(api, question)
    await api.post(f"/api/interactions/{item['interaction_id']}/answer", json={"answer": answer})

    reply = await turn_reply(api, session_id)
    assert final in reply, reply
    assert answer in tool_messages(sent_messages(llm_stub))[0]
    await close(api, session_id)


async def _step(api: ApiClient, llm_stub: LlmStub, thread: str, name: str, arguments: dict[str, Any]) -> Any:
    """One model call on ``thread`` whose model calls ``name`` once; the tool's result as the model read it."""
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": name, "arguments": arguments}}, {"content": f"{name} done"}])
    tools = ["session_input", "session_wait", "interaction_answer"]
    body = await called(api, {"input": text_input(f"call {name}"), "tools": tools, "thread": thread})
    assert body["answer"] == f"{name} done"
    return json.loads(str(last_tool_message(llm_stub)["content"]))


async def test_model_calls_drive_a_session_through_its_input_its_wait_and_the_answer(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api, thread = person(model_call_stack, uniq), uniq("driving")
    question, answer = uniq("which branch"), uniq("main")
    session_id = await opened(api, await template(api, uniq, kind_settings={"ask": {"question": question}}))

    accepted = await _step(api, llm_stub, thread, "session_input", {"session_id": session_id, "text": "go"})
    waited = await _step(
        api, llm_stub, thread, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}
    )
    assert waited["ask"]["question"] == question, waited
    answered = await _step(
        api,
        llm_stub,
        thread,
        "interaction_answer",
        {"interaction_id": waited["ask"]["interaction_id"], "answer": answer},
    )
    ended = await _step(
        api, llm_stub, thread, "session_wait", {"session_id": session_id, "input_id": accepted["input_id"]}
    )

    assert answered["status"] == "answered", answered
    assert answer in json.dumps(ended.get("message")), ended
    await close(api, session_id)
