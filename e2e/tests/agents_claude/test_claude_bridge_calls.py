"""The engine's calls of the platform's tools in a ``claude_code`` turn, on the holder's side, its engine and Claude
Code real and its model scripted: each call run under its ``call_id`` and its end handed to the model, a definition
listed to the model with its schema, the reach a turn's tools carry and its change, a call the stop ends, a call in
flight when its holder's worker is lost answered lost with the turn, the fake sandbox's compute ending with the worker
that holds it, and the platform's own ``ask`` tool. A call and a definition outside the reach, and a call naming a
turn that ended and no work, are states only the scripted engine reaches; a call presented again after a take-over
needs a compute that outlives its holder, which no host-process provider has."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_driving import (
    close,
    event,
    event_names,
    events_named,
    lose_the_holder,
    opened,
    state,
    template,
)
from tai42_e2e.stack import TaiStack

from ._claude_support import (
    CLAUDE_CODE,
    DONE,
    TAKE_OVER_CASE_TIMEOUT,
    claude_session,
    engine_home,
    kind_events,
    lost_with_its_compute,
    platform_call,
    played,
    playing,
    ran_turn,
    sent_turn,
    signed_in,
    told_results,
    tool_call,
    turn_ended,
    written_down,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_ECHO = "e2e_echo"
_SLEEP = "e2e_sleep"


def _out_of_reach(tool: str) -> str:
    return f"tool {tool} is not in the session's reach"


def _told(llm_stub: LlmStub, reply: int = 1) -> tuple[str, bool]:
    """What the model was told, in its call after its reply ``reply - 1``, of the tool call that reply made."""
    (told,) = told_results(llm_stub.message_turns[reply])
    return told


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
    text, is_error = _told(llm_stub)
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
    text, is_error = _told(llm_stub)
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
@pytest.mark.needs("process:restart", "mutable")
async def test_a_call_in_flight_at_a_take_over_is_answered_lost_with_its_turn_lost_with_the_compute(
    takeover_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.script([platform_call(_SLEEP, seconds=25), DONE])
    api = await signed_in(takeover_stack, uniq)
    session_id = await claude_session(api, uniq, tools=[_SLEEP])
    number = await sent_turn(api, session_id, "sleep")
    made = await event(api, session_id, "bridge.call")
    call_id = made["data"]["call_id"]
    lose_the_holder(takeover_stack)

    await lost_with_its_compute(api, session_id, number, llm_stub)
    lost = f"call {call_id} was lost with its worker"
    results = [frame["data"] for frame in await events_named(api, session_id, "bridge.result")]
    assert [(result["call_id"], result["error"]) for result in results] == [(call_id, lost)]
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
    text, is_error = _told(llm_stub)
    assert (is_error, "main" in text) == (False, True)
    await close(api, session_id)


async def test_a_call_and_a_definition_of_a_tool_outside_the_reach_are_answered_with_the_platform_s_refusal(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_ECHO])
    refusal = _out_of_reach(_SLEEP)
    turn = [
        {"call": _SLEEP, "arguments": {"seconds": 1}},
        {"describe": _SLEEP},
        {"event": "error", "data": {"code": "describe_failed", "message": refusal}},
    ]
    number = await played(api, session_id, turn)

    called, described = await written_down(engine_home(claude_agent_stack, session_id), "requests", 2)
    assert (called["call"]["ok"], called["call"]["error"]) == (False, refusal)
    assert described["describe"] == {"name": _SLEEP, "error": refusal}
    (result,) = await events_named(api, session_id, "bridge.result")
    assert (result["data"]["call_id"], result["data"]["error"]) == (called["call"]["call_id"], refusal)
    assert (await kind_events(api, session_id, number))[0] == ("error", {"code": "describe_failed", "message": refusal})
    await close(api, session_id)


async def test_a_call_naming_a_turn_that_ended_and_no_work_is_refused_and_never_runs(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, keep_running=True, tools=[_ECHO])
    number = await played(api, session_id, after=[{"call": _ECHO, "arguments": {"payload": "late"}}])

    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert (ended["call"]["ok"], ended["call"]["error"]) == (False, f"turn {number} ended")
    assert "bridge.call" not in await event_names(api, session_id)
    await state(api, session_id, "idle")
    await close(api, session_id)
