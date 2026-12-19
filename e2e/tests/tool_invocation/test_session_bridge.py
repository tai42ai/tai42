"""A session turn's tool call through the bridge: one ``bridge.call`` and its ``bridge.result``, the turn's row its own.

The fake kind's script calls a tool through ``rt.bridge`` and answers the result as its text; a stop ends a call in
flight with the stopped result.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from tai42_e2e.session_log import event, events, final_text
from tai42_e2e.session_rows import state, turn_row
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind", "probe-tools")


async def test_a_bridge_call_runs_the_tool_once_under_the_turn_and_its_usage_is_the_turn_s(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"call_tool": "e2e_echo", "call_arguments": {"payload": "bridged"}}
    session_id = await opened(api, await template(api, uniq, tools=["e2e_echo"], kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "call"})
    detail = await state(api, session_id, "idle")
    assert json.loads(await final_text(api, session_id, 1)) == {"ok": True, "result": "bridged", "error": None}
    logged = await events(api, session_id)
    (call,) = [frame for frame in logged if frame["event"] == "bridge.call"]
    (result,) = [frame for frame in logged if frame["event"] == "bridge.result"]
    assert call["data"]["call_id"] == result["data"]["call_id"]
    assert (call["turn"], result["turn"], result["data"]["ok"]) == (1, 1, True)
    assert detail["usage"] == {"turns": 1, "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}

    row = await turn_row(api, session_id, 1)
    assert (row["kind"], row["door"]) == ("turn", "api:sessions")
    await close(api, session_id)


async def test_a_call_outside_the_reach_is_refused(sessions_stack: TaiStack, uniq: Callable[[str], str]) -> None:
    api = person(sessions_stack, uniq)
    script = {"call_tool": "e2e_no_such_tool", "call_arguments": {}}
    session_id = await opened(api, await template(api, uniq, tools=["e2e_echo"], kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "call"})
    await state(api, session_id, "idle")
    answered = json.loads(await final_text(api, session_id, 1))
    assert answered == {"ok": False, "result": None, "error": "tool e2e_no_such_tool is not in the session's reach"}
    await close(api, session_id)


async def test_a_stop_ends_the_bridge_call_in_flight_with_the_stopped_result(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"call_tool": "e2e_sleep", "call_arguments": {"seconds": 25}}
    session_id = await opened(api, await template(api, uniq, tools=["e2e_sleep"], kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "call"})
    call = await event(api, session_id, "bridge.call")
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    result = await event(api, session_id, "bridge.result")
    stopped = f"call {call['data']['call_id']} was stopped"
    assert result["data"]["call_id"] == call["data"]["call_id"]
    assert (result["data"]["ok"], result["data"]["error"]) == (False, stopped)
    ended = await event(api, session_id, "turn.ended")
    assert ended["data"]["stopped"] is True
    assert json.loads(await final_text(api, session_id, 1)) == {"ok": False, "result": None, "error": stopped}
    await close(api, session_id)
