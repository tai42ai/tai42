"""Work inside a session: a background work outlives its turn on ``open_work``, keeps the idle rule from sleeping
the compute and refuses a version move, and reports its end in the log — its result bounded at
``rt.event_result_max_bytes``, the whole at its ``result_path`` past it —; a call the engine awaits inside its turn is
the turn's own ``tool.call`` / ``tool.result``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.manifests.sessions import SESSIONS_EVENT_RESULT_MAX_BYTES
from tai42_e2e.session_driving import SESSION_DEADLINE, close, event, events, opened, person, state, template
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async
from tai42_e2e_kinds.engine import ENGINE_TOOL

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

_WHOLE_RESULT_BYTES = SESSIONS_EVENT_RESULT_MAX_BYTES + 1000


async def _compute(api: ApiClient, session_id: str) -> str:
    return str((await api.get(f"/api/sessions/{session_id}"))["compute"])


async def test_a_background_work_outlives_its_turn_holds_the_compute_up_and_reports_its_whole_result(
    sessions_clock_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_clock_stack, uniq)
    working = await opened(
        api,
        await template(api, uniq, kind_settings={"background": True, "background_result_bytes": _WHOLE_RESULT_BYTES}),
    )
    resting = await opened(api, await template(api, uniq))
    await api.post(f"/api/sessions/{working}/input", json={"text": "start"})
    await api.post(f"/api/sessions/{resting}/input", json={"text": "rest"})
    started = await event(api, working, "background.started")
    await state(api, working, "idle")
    detail = await api.get(f"/api/sessions/{working}")
    assert detail["open_work"] == {started["data"]["work_id"]: 1}
    moving = await api.request_raw("POST", f"/api/sessions/{working}/agent-version", json={})
    assert (moving.status_code, moving.json()["error"]) == (409, "the session has 1 open work items")

    async def rested() -> bool:
        return await _compute(api, resting) == "asleep"

    await wait_for_async(rested, deadline=SESSION_DEADLINE, message="the idle session was never slept")
    assert await _compute(api, working) != "asleep"
    assert "session.asleep" not in [frame["event"] for frame in await events(api, working)]

    await api.post(f"/api/sessions/{working}/input", json={"text": "finish"})
    finished = await event(api, working, "background.finished")
    assert finished["data"]["work_id"] == started["data"]["work_id"]
    assert finished["data"]["result"] == "r" * SESSIONS_EVENT_RESULT_MAX_BYTES
    path = finished["data"]["result_path"]
    whole = await api.request_raw("GET", f"/api/sessions/{working}/files/{path}")
    assert whole.content == b"r" * _WHOLE_RESULT_BYTES
    await state(api, working, "idle")
    assert started["data"]["work_id"] not in (await api.get(f"/api/sessions/{working}"))["open_work"]
    await close(api, working)
    await close(api, resting)


async def test_a_call_the_engine_awaits_in_its_turn_is_one_tool_call_and_no_work(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    session_id = await opened(api, await template(api, uniq, kind_settings={"engine_tool": True}))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "look it up"})
    await state(api, session_id, "idle")
    logged = await events(api, session_id)
    (call,) = [frame for frame in logged if frame["event"] == "tool.call"]
    (result,) = [frame for frame in logged if frame["event"] == "tool.result"]
    assert (call["turn"], result["turn"]) == (1, 1)
    assert call["data"]["call_id"] == result["data"]["call_id"]
    assert (call["data"]["name"], result["data"]["ok"]) == (ENGINE_TOOL, True)
    assert logged.index(call) < logged.index(result)
    assert not [frame for frame in logged if frame["event"].startswith("background.")]
    assert (await api.get(f"/api/sessions/{session_id}"))["open_work"] == {}
    await close(api, session_id)
