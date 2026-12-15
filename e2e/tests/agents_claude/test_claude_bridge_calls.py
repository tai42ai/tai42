"""The engine's calls of the platform's tools in a ``claude_code`` turn, on the holder's side: each call run under the
frame's ``call_id`` and its end handed back, a tool outside the reach refused with the platform's text, a call naming
a turn that ended and no work refused, a definition asked for, the reach the ``turn`` frame carries and its change, a
call the stop ends, a call presented again after a take-over answered from the log, and the platform's own ``ask``
tool."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.session_driving import (
    TAKE_OVER_DEADLINE,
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
    PLAYS_EACH_INPUT,
    engine_home,
    kind_events,
    play,
    played,
    playing,
    sent_turn,
    signed_in,
    steps,
    turn_ended,
    written_down,
)

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:claude_code", "files")

_ECHO = "e2e_echo"
_SLEEP = "e2e_sleep"


def _out_of_reach(tool: str) -> str:
    return f"tool {tool} is not in the session's reach"


async def test_a_call_runs_under_the_frame_s_call_id_and_its_result_reaches_the_engine(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_ECHO])
    await played(api, session_id, [{"call": _ECHO, "arguments": {"payload": "ping"}}])

    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    call_id = ended["call"]["call_id"]
    assert ended["call"]["ok"] is True
    (made,) = await events_named(api, session_id, "bridge.call")
    assert made["data"] == {"call_id": call_id, "name": _ECHO, "arguments": {"payload": "ping"}}
    (result,) = await events_named(api, session_id, "bridge.result")
    assert (result["data"]["call_id"], result["data"]["ok"]) == (call_id, True)
    assert result["data"]["result"] == ended["call"]["result"]
    assert "ping" in json.dumps(ended["call"]["result"])
    assert "ask" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_call_the_tool_fails_hands_the_engine_the_platform_s_error_as_it_logged_it(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_ECHO])
    await played(api, session_id, [{"call": _ECHO, "arguments": {"unknown": "argument"}}])

    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert ended["call"]["ok"] is False
    (result,) = await events_named(api, session_id, "bridge.result")
    assert result["data"]["call_id"] == ended["call"]["call_id"]
    assert (result["data"]["ok"], result["data"]["error"]) == (False, ended["call"]["error"])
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


async def test_a_definition_of_a_tool_of_the_reach_is_answered_with_its_name_and_schema(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_ECHO])
    await played(api, session_id, [{"describe": _ECHO}])

    (described,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    definition = described["describe"]["definition"]
    assert definition["name"] == _ECHO
    assert "payload" in json.dumps(definition["schema"])
    (written,) = await written_down(engine_home(claude_agent_stack, session_id), "turns", 1)
    (listed,) = [tool for tool in written["frame"]["reach"] if tool["name"] == _ECHO]
    assert listed["description"] == definition["description"]
    await close(api, session_id)


async def test_a_bridge_call_under_the_default_mode_runs_with_no_ask(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    settings = {"permission_mode": "default"}
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_ECHO], kind_settings=settings)
    await played(api, session_id, [{"call": _ECHO, "arguments": {"payload": "unasked"}}])

    (ended,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert ended["call"]["ok"] is True
    assert "ask" not in await event_names(api, session_id)
    await close(api, session_id)


async def test_a_change_of_the_reach_is_logged_once_and_the_next_turn_frame_carries_the_new_reach(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = await signed_in(claude_agent_stack, uniq)
    play(claude_agent_stack, PLAYS_EACH_INPUT)
    agent = await template(api, uniq, kind=CLAUDE_CODE, tools=[_ECHO, _SLEEP])
    session_id = await opened(api, agent)
    await played(api, session_id)
    moved = {"kind": CLAUDE_CODE, "instructions": "Answer in one line.", "tools": [_ECHO]}
    await api.post(f"/api/agents/{agent}/versions", json=moved)
    await api.post(f"/api/sessions/{session_id}/agent-version", json={})
    await event(api, session_id, "session.agent_version")
    await played(api, session_id)

    changed = await event(api, session_id, "tools.changed")
    assert (changed["turn"], changed["data"]) == (0, {"added": [], "removed": [_SLEEP]})
    first, second = await written_down(engine_home(claude_agent_stack, session_id), "turns", 2)
    assert {_ECHO, _SLEEP} <= {tool["name"] for tool in first["frame"]["reach"]}
    reach = {tool["name"] for tool in second["frame"]["reach"]}
    assert _ECHO in reach
    assert _SLEEP not in reach
    await close(api, session_id)


async def test_a_call_in_flight_at_a_stop_is_answered_stopped_and_the_turn_ends_stopped(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=[_SLEEP])
    turn = [{"call": _SLEEP, "arguments": {"seconds": 25}}, {"interrupted": True}]
    number = await sent_turn(api, session_id, steps(turn))
    made = await event(api, session_id, "bridge.call")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": number}

    ended = await turn_ended(api, session_id, number)
    assert ended["data"]["stopped"] is True
    stopped = f"call {made['data']['call_id']} was stopped"
    (answered,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert answered["call"] == {"call_id": made["data"]["call_id"], "ok": False, "error": stopped}
    (result,) = await events_named(api, session_id, "bridge.result")
    assert (result["data"]["ok"], result["data"]["error"]) == (False, stopped)
    await state(api, session_id, "idle")
    await close(api, session_id)


@pytest.mark.needs("process:restart", "mutable")
async def test_a_call_presented_again_after_a_take_over_is_answered_from_the_log_and_its_turn_goes_on(
    takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(takeover_stack, uniq, tools=[_SLEEP])
    number = await sent_turn(api, session_id, steps([{"call": _SLEEP, "arguments": {"seconds": 25}}]))
    made = await event(api, session_id, "bridge.call")
    call_id = made["data"]["call_id"]
    lose_the_holder(takeover_stack)

    ended = await turn_ended(api, session_id, number, deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is False
    lost = f"call {call_id} was lost with its worker"
    (answered,) = await written_down(engine_home(takeover_stack, session_id), "requests", 1)
    assert answered["call"] == {"call_id": call_id, "ok": False, "error": lost}
    results = [frame["data"] for frame in await events_named(api, session_id, "bridge.result")]
    assert [(result["call_id"], result["error"]) for result in results] == [(call_id, lost)]
    names = await event_names(api, session_id)
    assert (names.count("turn.started"), names.count("turn.ended")) == (1, 1)
    await close(api, session_id)


async def test_the_platform_s_ask_tool_called_by_the_engine_asks_the_person_and_hands_back_the_answer(
    claude_agent_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api, session_id = await playing(claude_agent_stack, uniq, tools=["ask"])
    question = uniq("which-branch")
    number = await sent_turn(api, session_id, steps([{"call": "ask", "arguments": {"question": question}}]))
    asked = await event(api, session_id, "ask")
    assert asked["data"]["question"] == question
    await state(api, session_id, "waiting")
    await api.post(f"/api/interactions/{asked['data']['ask_id']}/answer", json={"answer": "main"})

    await turn_ended(api, session_id, number)
    (answered,) = await written_down(engine_home(claude_agent_stack, session_id), "requests", 1)
    assert answered["call"]["call_id"] == asked["data"]["call_id"]
    assert answered["call"]["ok"] is True
    assert "main" in json.dumps(answered["call"]["result"])
    await close(api, session_id)
