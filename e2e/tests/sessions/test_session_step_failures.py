"""A step of the engine that fails fails the session under that step's code, its compute ended and its work lost, and
the next input wakes the session again: a start at the open — raised, or failed through the kind's ``rt.fail`` in one
write —, before a turn or at a take-over that finds the engine gone, a placement before a turn.

The fake kind's script fails the step it names at every call, or at the calls it numbers per session.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_e2e.session_driving import (
    TAKE_OVER_DEADLINE,
    close,
    event,
    events,
    final_text,
    lose_the_holder,
    opened,
    person,
    state,
    template,
)
from tai42_e2e.session_holds import held_call_script, release_held_call, wait_for_held_call
from tai42_e2e.stack import TaiStack

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_a_start_that_raises_at_a_keep_running_open_fails_it_and_answers_the_waiting_put(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"fail_at": "start", "fail_text": "the engine would not start"}
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    waiting = await api.request_raw("PUT", f"/api/sessions/{session_id}/files/x.txt", content=b"x")
    assert (waiting.status_code, waiting.json()["error"]) == (
        409,
        f"session {session_id} failed to open: the engine would not start",
    )
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "start_failed", "message": "the engine would not start"}
    detail = await state(api, session_id, "failed")
    assert detail["compute"] == "none"
    assert "session.opened" not in [frame["event"] for frame in await events(api, session_id)]
    await close(api, session_id)


async def test_a_start_failed_through_the_kind_at_a_keep_running_open_fails_it_once_and_answers_the_waiting_put(
    sessions_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    api = person(sessions_stack, uniq)
    script = held_call_script(
        tmp_path, "start", fail_at="start", fail_code="engine_refused", fail_text="the engine refused to start"
    )
    agent = await template(api, uniq, keep_running=True, kind_settings=script)
    session_id = (await api.post("/api/sessions", json={"agent": agent}))["id"]
    wait_for_held_call(tmp_path, "start")
    waiting = asyncio.ensure_future(api.request_raw("PUT", f"/api/sessions/{session_id}/files/x.txt", content=b"x"))
    release_held_call(tmp_path)

    put = await waiting
    assert (put.status_code, put.json()["error"]) == (
        409,
        f"session {session_id} failed to open: the engine refused to start",
    )
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "engine_refused", "message": "the engine refused to start"}
    names = [frame["event"] for frame in await events(api, session_id)]
    assert (names.count("session.failed"), "session.opened" in names, "error" in names) == (1, False, False)
    assert (await state(api, session_id, "failed"))["compute"] == "none"
    await close(api, session_id)


async def test_a_placement_that_raises_drops_the_input_under_placement_failed(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"fail_at": "place", "fail_text": "the token did not land"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    sent = await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "placement_failed", "message": "the token did not land"}
    dropped = await event(api, session_id, "input.dropped")
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (sent["input_id"], "failed")
    assert "turn.started" not in [frame["event"] for frame in await events(api, session_id)]
    await close(api, session_id)


async def test_a_start_failing_on_its_own_terms_before_a_turn_takes_its_code_once(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"fail_at": "start", "fail_code": "engine_license", "fail_text": "the engine's license lapsed"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "hi"})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"] == {"code": "engine_license", "message": "the engine's license lapsed"}
    await state(api, session_id, "failed")
    names = [frame["event"] for frame in await events(api, session_id)]
    assert names.count("session.failed") == 1
    assert "turn.started" not in names
    await close(api, session_id)


async def test_a_start_that_failed_once_leaves_the_next_input_to_wake_the_session_and_run(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"fail_at": "start", "fail_calls": [1], "fail_text": "down once"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    first = await api.post(f"/api/sessions/{session_id}/input", json={"text": "one"})
    await event(api, session_id, "session.failed")
    assert (await state(api, session_id, "failed"))["compute"] == "none"

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "two"})
    started = await event(api, session_id, "turn.started")
    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, started["turn"]) == "echo: two"
    logged = await events(api, session_id)
    (dropped,) = [frame for frame in logged if frame["event"] == "input.dropped"]
    assert (dropped["data"]["input_id"], dropped["data"]["cause"]) == (first["input_id"], "failed")
    names = [frame["event"] for frame in logged]
    assert (names.count("session.failed"), names.count("turn.started")) == (1, 1)
    await close(api, session_id)


async def test_a_failure_with_work_open_loses_the_work_under_failed(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_stack, uniq)
    script = {"background": True, "fail_at": "place", "fail_calls": [2], "fail_text": "the token did not land"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "start"})
    await event(api, session_id, "background.started")
    await state(api, session_id, "idle")

    await api.post(f"/api/sessions/{session_id}/input", json={"text": "next"})
    failed = await event(api, session_id, "session.failed")
    assert failed["data"]["code"] == "placement_failed"
    logged = await events(api, session_id)
    (lost,) = [frame for frame in logged if frame["event"] == "background.lost"]
    assert (lost["turn"], lost["data"]["cause"]) == (1, "failed")
    assert "background.finished" not in [frame["event"] for frame in logged]
    assert (await api.get(f"/api/sessions/{session_id}"))["open_work"] == {}
    await close(api, session_id)


async def test_a_start_failing_at_a_take_over_that_finds_the_engine_gone_fails_the_session(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {
        "attach_state": "gone",
        "fail_at": "start",
        "fail_calls": [2],
        "fail_text": "the engine would not restart",
    }
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    lose_the_holder(sessions_takeover_stack)

    failed = await event(api, session_id, "session.failed", deadline=TAKE_OVER_DEADLINE)
    assert failed["data"] == {"code": "start_failed", "message": "the engine would not restart"}
    assert (await state(api, session_id, "failed"))["compute"] == "none"
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "back"})
    await event(api, session_id, "turn.ended")
    assert await final_text(api, session_id, 1) == "echo: back"
    names = [frame["event"] for frame in await events(api, session_id)]
    assert (names.count("session.failed"), names.count("turn.started")) == (1, 1)
    await close(api, session_id)
