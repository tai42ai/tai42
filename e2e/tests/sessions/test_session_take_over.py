"""A holder lost with its worker, its session taken over by the next holder once the lease lapses.

The worker is killed outright and respawned on the take-over stack, whose leases lapse within
seconds. The fake kind's script names the state its engine reports at the take-over's ``attach``:
``idle`` leaves a running engine as it is, ``gone`` has the holder start it again (a ``keep_running``
engine opening a turn of its own at each start counts them), and ``mid_turn`` hands the held turn
back to the engine, which runs it on to its end. A bridge call in flight when its worker is lost is answered lost by
the next holder and recorded on its turn's row. A holder whose worker stalled past its lease, frozen while the other
replica takes the session over, is stopped by its fence when it goes on and writes nothing more.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.session_driving import (
    FIRST_REPLICA,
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
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


def _engine_turns(logged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        frame
        for frame in logged
        if frame["event"] == "turn.started" and frame["data"].get("origin", {}).get("source") == "engine"
    ]


async def test_an_idle_engine_is_reattached_and_the_next_input_runs_on_it(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_event": "started", "attach_state": "idle"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await event(api, session_id, "turn.ended")
    lose_the_holder(sessions_takeover_stack)
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "after"})
    await event(api, session_id, "turn.ended", count=2, deadline=TAKE_OVER_DEADLINE)
    assert await final_text(api, session_id, 2) == "echo: after"
    logged = await events(api, session_id)
    assert len(_engine_turns(logged)) == 1
    assert "session.failed" not in [frame["event"] for frame in logged]
    await close(api, session_id)


async def test_a_gone_engine_of_a_keep_running_session_is_started_again(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_event": "started", "attach_state": "gone"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await event(api, session_id, "turn.ended")
    lose_the_holder(sessions_takeover_stack)
    await event(api, session_id, "turn.ended", count=2, deadline=TAKE_OVER_DEADLINE)
    assert len(_engine_turns(await events(api, session_id))) == 2
    await close(api, session_id)


async def test_a_turn_the_engine_still_runs_is_taken_up_and_ends_once(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"hold": True, "attach_state": "mid_turn"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    lose_the_holder(sessions_takeover_stack)
    assert await api.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": 1}
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"]["stopped"] is True
    await state(api, session_id, "idle")
    logged = await events(api, session_id)
    names = [frame["event"] for frame in logged]
    assert (names.count("turn.started"), names.count("turn.ended"), names.count("message.final")) == (1, 1, 1)
    assert not [frame for frame in logged if frame["event"] == "error"]
    await close(api, session_id)


async def test_a_turn_no_engine_runs_is_ended_as_lost_with_its_worker(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"hold": True, "attach_state": "idle"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    lose_the_holder(sessions_takeover_stack)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    lost = await event(api, session_id, "error")
    assert lost["data"] == {"code": "worker_lost", "message": "turn 1 was lost with its worker"}
    await state(api, session_id, "idle")
    # The input the lost holder took is never run again.
    names = [frame["event"] for frame in await events(api, session_id)]
    assert (names.count("turn.started"), "message.final" in names) == (1, False)
    await close(api, session_id)


@pytest.mark.needs("probe-tools")
async def test_a_bridge_call_lost_with_its_worker_is_answered_lost_and_recorded_on_its_turn_s_row(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"call_tool": "e2e_sleep", "call_arguments": {"seconds": 25}, "attach_state": "gone"}
    session_id = await opened(api, await template(api, uniq, tools=["e2e_sleep"], kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "call"})
    call = await event(api, session_id, "bridge.call")
    call_id = call["data"]["call_id"]
    # The respawned worker finds the compute its lost worker ran asleep: the engine is gone with it.
    lose_the_holder(sessions_takeover_stack)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    lost = f"call {call_id} was lost with its worker"
    result = await event(api, session_id, "bridge.result")
    assert result["data"] == {"call_id": call_id, "name": "e2e_sleep", "ok": False, "error": lost}
    assert result["turn"] == 1

    async def ended_row() -> dict[str, Any] | None:
        page = await api.get("/api/runs?pageSize=200")
        rows = [row for row in page["items"] if row.get("runId") == f"turn-{session_id}-1" and row.get("endedAt")]
        return rows[0] if rows else None

    row = await wait_for_async(ended_row, deadline=30.0, message="the lost turn's row was never ended")
    assert row["outcome"] == "aborted"
    (entry,) = row["calls"]
    assert (entry["call_id"], entry["name"], entry["ok"], entry["error"]) == (call_id, "e2e_sleep", False, lost)
    assert (entry["attempts"], entry["cost_usd"], entry["connection"]) == ([], None, None)
    await close(api, session_id)


@pytest.mark.needs("topology:replicas", "process:freeze")
async def test_a_holder_that_lost_its_lease_writes_nothing_when_it_goes_on(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_takeover_stack
    owner = uniq("session-owner").replace("_", "-")
    key = seed_editor_principal(stack.infra, stack.resources, owner_id=owner, key_id=f"{owner}-key")
    holding = key.api(stack.base_url(stack.port_a))
    other = key.api(stack.base_url(stack.port_b))
    session_id = await opened(holding, await template(holding, uniq, kind_settings={"hold": True}))
    assert (await holding.post(f"/api/sessions/{session_id}/input", json={"text": "held"}))["turn"] == 1
    await event(holding, session_id, "turn.started")
    # The holding replica stalls past its lease; the other replica's walk takes the session over.
    stack.freeze(FIRST_REPLICA)
    try:
        ended = await event(other, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
        assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    finally:
        stack.thaw(FIRST_REPLICA)

    # The stalled holder's renewal meets the fence and it stops; the session goes on under the new holder alone.
    assert (await other.post(f"/api/sessions/{session_id}/input", json={"text": "after"}))["input_id"]
    started = await event(other, session_id, "turn.started", count=2, deadline=TAKE_OVER_DEADLINE)
    assert await other.post(f"/api/sessions/{session_id}/stop", json={}) == {"turn": started["turn"]}
    await event(other, session_id, "turn.ended", count=2)
    logged = await events(other, session_id)
    ended_turns = [(frame["turn"], frame["data"].get("cause")) for frame in logged if frame["event"] == "turn.ended"]
    assert ended_turns == [(1, "worker lost"), (started["turn"], None)]
    lost = [frame["data"]["code"] for frame in logged if frame["event"] == "error"]
    assert lost == ["worker_lost"]
    await close(other, session_id)
