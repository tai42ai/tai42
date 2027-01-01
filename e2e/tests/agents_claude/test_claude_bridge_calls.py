"""The engine's calls of the platform's tools in a ``claude_code`` turn, on the holder's side, its engine and Claude
Code real and its model scripted: each call run under its ``call_id`` and its end handed to the model, a definition
listed to the model with its schema, the reach a turn's tools carry and its change, a call the stop ends, a call
presented again after a take-over answered from the log, and the platform's own ``ask`` tool."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.holding_worker import TAKE_OVER_DEADLINE
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_log import event, event_names, events_named
from tai42_e2e.session_rows import state
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    CLAUDE_CODE,
    DONE,
    SCRIPTED_LEG,
    TAKE_OVER_CASE_TIMEOUT,
    claude_session,
    lose_the_holder_for_good,
    platform_call,
    ran_turn,
    sent_turn,
    signed_in,
    told_of_the_first_call,
    told_results,
    tool_call,
    turn_ended,
)

# The stack runs no backend, so the module is ``backendless``.
pytestmark = [
    pytest.mark.backendless,
    pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files"),
    SCRIPTED_LEG,
]

_ECHO = "e2e_echo"
_SLEEP = "e2e_sleep"


def _search(tool: str) -> dict[str, object]:
    """The model's reply that loads the definition of the platform's tool ``tool``."""
    return tool_call("ToolSearch", query=f"select:mcp__tai42__{tool}", max_results=1)


async def test_a_call_runs_under_its_call_id_and_its_result_reaches_the_model(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([platform_call(_ECHO, payload="ping"), DONE])
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq, tools=[_ECHO])

    (made,) = await events_named(api, session_id, "bridge.call")
    call_id = made["data"]["call_id"]
    assert made["data"] == {"call_id": call_id, "name": _ECHO, "arguments": {"payload": "ping"}}
    (result,) = await events_named(api, session_id, "bridge.result")
    assert (result["data"]["call_id"], result["data"]["ok"]) == (call_id, True)
    text, is_error = told_of_the_first_call(llm_stub)
    assert (json.loads(text), is_error) == (result["data"]["result"], False)
    assert "ping" in text
    assert "ask" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_call_the_tool_fails_hands_the_model_the_platform_s_error_as_it_logged_it(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([platform_call(_ECHO, unknown="argument"), DONE])
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq, tools=[_ECHO])

    (made,) = await events_named(api, session_id, "bridge.call")
    (result,) = await events_named(api, session_id, "bridge.result")
    assert (result["data"]["call_id"], result["data"]["ok"]) == (made["data"]["call_id"], False)
    text, is_error = told_of_the_first_call(llm_stub)
    # Claude Code adds the tool's schema after the error of a call it had not loaded the definition of.
    assert (text.startswith(result["data"]["error"]), is_error) == (True, True)
    await close(api, session_id)


async def test_a_definition_of_a_tool_of_the_reach_is_listed_to_the_model_with_its_name_and_schema(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([_search(_ECHO), DONE])
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq, tools=[_ECHO])

    _, loaded = llm_stub.message_turns
    (listed,) = [tool for tool in loaded["tools"] if tool["name"] == f"mcp__tai42__{_ECHO}"]
    assert "payload" in json.dumps(listed["input_schema"])
    assert listed["description"]
    await close(api, session_id)


async def test_a_bridge_call_under_the_default_mode_runs_with_no_ask(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([platform_call(_ECHO, payload="unasked"), DONE])
    settings = {"permission_mode": "default"}
    api, session_id, _ = await ran_turn(claude_agent_stack, uniq, tools=[_ECHO], kind_settings=settings)

    (result,) = await events_named(api, session_id, "bridge.result")
    assert result["data"]["ok"] is True
    assert "ask" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_change_of_the_reach_is_logged_once_and_the_next_turn_s_tools_are_the_new_reach(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([DONE, platform_call(_SLEEP, seconds=0), DONE])
    api = await signed_in(claude_agent_stack, uniq)
    agent = await template(api, uniq, kind=CLAUDE_CODE, tools=[_ECHO, _SLEEP])
    session_id = await opened(api, agent)
    await turn_ended(api, session_id, await sent_turn(api, session_id, "first"))
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "tools": [_ECHO]}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await turn_ended(api, session_id, await sent_turn(api, session_id, "second"))

    changed = await event(api, session_id, "tools.changed")
    assert (changed["turn"], changed["data"]) == (0, {"added": [], "removed": [_SLEEP]})
    assert f"mcp__tai42__{_SLEEP}" in json.dumps(llm_stub.message_turns[0])
    # The tool left the reach: Claude Code refuses the model's call of it, and nothing reaches the platform.
    (refused, is_error), *_ = told_results(llm_stub.message_turns[2])
    assert (_SLEEP in refused, is_error) == (True, True)
    assert "bridge.call" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_call_in_flight_at_a_stop_is_answered_stopped_and_the_turn_ends_stopped(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([platform_call(_SLEEP, seconds=25), DONE])
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq, tools=[_SLEEP])
    number = await sent_turn(api, session_id, "sleep")
    made = await event(api, session_id, "bridge.call")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    ended = await turn_ended(api, session_id, number)
    assert ended["data"]["stopped"] is True
    (result,) = await events_named(api, session_id, "bridge.result")
    stopped = f"call {made['data']['call_id']} was stopped"
    assert (result["data"]["call_id"], result["data"]["ok"], result["data"]["error"]) == (
        made["data"]["call_id"],
        False,
        stopped,
    )
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.timeout(TAKE_OVER_CASE_TIMEOUT)
@pytest.mark.needs("topology:replicas", "process:restart", "mutable")
async def test_a_call_presented_again_after_a_take_over_is_answered_from_the_log_and_its_turn_goes_on(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([platform_call(_SLEEP, seconds=25), DONE])
    api = await signed_in(takeover_stack, uniq)
    session_id = await claude_session(api, uniq, tools=[_SLEEP])
    number = await sent_turn(api, session_id, "sleep")
    made = await event(api, session_id, "bridge.call")
    call_id = made["data"]["call_id"]
    api = await lose_the_holder_for_good(takeover_stack, api, session_id)

    ended = await turn_ended(api, session_id, number, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    lost = f"call {call_id} was lost with its worker"
    text, is_error = told_of_the_first_call(llm_stub)
    assert (text.startswith(lost), is_error) == (True, True)
    results = [frame["data"] for frame in await events_named(api, session_id, "bridge.result")]
    assert [(result["call_id"], result["error"]) for result in results] == [(call_id, lost)]
    names = await event_names(api, session_id)
    assert [names.count(name) for name in ("turn.started", "bridge.call", "turn.ended")] == [1, 1, 1]
    await close(api, session_id)


async def test_the_platform_s_ask_tool_called_by_the_model_asks_the_person_and_hands_back_the_answer(
    claude_agent_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    question = uniq("which-branch")
    llm_stub.script([platform_call("ask", question=question), DONE])
    api = await signed_in(claude_agent_stack, uniq)
    session_id = await claude_session(api, uniq, tools=["ask"])
    number = await sent_turn(api, session_id, "ask")
    asked = await event(api, session_id, "ask")
    assert asked["data"]["question"] == question
    await state(api, session_id, "waiting")
    await api.post(f"/api/interactions/{asked['data']['ask_id']}/answer", json={"answer": "main"})

    await turn_ended(api, session_id, number)
    (result,) = await events_named(api, session_id, "bridge.result")
    assert result["data"]["call_id"] == asked["data"]["call_id"]
    text, is_error = told_of_the_first_call(llm_stub)
    assert (is_error, "main" in text) == (False, True)
    await close(api, session_id)
