"""A holder lost with its worker, its session taken over by the next holder once the lease lapses.

The worker is killed outright and respawned on the take-over stack, whose leases lapse within
seconds. The fake kind's script names the state its engine reports at the take-over's ``attach``:
``idle`` leaves a running engine as it is, ``gone`` has the holder start it again (a ``keep_running``
engine opening a turn of its own at each start counts them), and ``mid_turn`` hands the held turn
back to the engine, which runs it on to its end; a turn no engine runs ends ``worker lost`` with its own usage on its
row, never its work's. A bridge call in flight when its worker is lost is answered lost by the next holder and
recorded on its turn's row. A holder whose worker stalled past its lease, frozen while the other replica takes the
session over, is stopped by its fence when it goes on and writes nothing more.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.holding_worker import (
    TAKE_OVER_DEADLINE,
    holding_process,
    lose_the_holder,
    port_beside,
    respawn_after_the_engine_ended_it,
)
from tai42_e2e.seeding import seed_editor_principal
from tai42_e2e.session_log import engine_turns, event, event_names, events, events_named, input_reply
from tai42_e2e.session_rows import state, turn_row
from tai42_e2e.session_setup import close, opened, person, template
from tai42_e2e.session_store import hold_released
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.engine import WORK_TOKENS

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")


async def test_an_idle_engine_is_reattached_and_the_next_input_runs_on_it(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_event": "started", "attach_state": "idle"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await event(api, session_id, "turn.ended")
    await lose_the_holder(sessions_takeover_stack, session_id)
    assert await input_reply(api, session_id, "after", deadline=TAKE_OVER_DEADLINE) == "echo: after"
    logged = await events(api, session_id)
    assert len(engine_turns(logged)) == 1
    assert "session.failed" not in [frame["event"] for frame in logged]
    await close(api, session_id)


async def test_a_gone_engine_of_a_keep_running_session_is_started_again(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"engine_event": "started", "attach_state": "gone"}
    session_id = await opened(api, await template(api, uniq, keep_running=True, kind_settings=script))
    await event(api, session_id, "turn.ended")
    await lose_the_holder(sessions_takeover_stack, session_id)
    await event(api, session_id, "turn.ended", count=2, deadline=TAKE_OVER_DEADLINE)
    assert len(engine_turns(await events(api, session_id))) == 2
    await close(api, session_id)


async def test_a_turn_the_engine_still_runs_is_taken_up_and_ends_once(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(sessions_takeover_stack, uniq)
    script = {"hold": True, "attach_state": "mid_turn"}
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "long"})
    await event(api, session_id, "turn.started")
    await lose_the_holder(sessions_takeover_stack, session_id)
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
    await lose_the_holder(sessions_takeover_stack, session_id)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    lost = await event(api, session_id, "error")
    assert lost["data"] == {"code": "worker_lost", "message": "turn 1 was lost with its worker"}
    await state(api, session_id, "idle")
    # The input the lost holder took is never run again.
    names = await event_names(api, session_id)
    assert (names.count("turn.started"), "message.final" in names) == (1, False)
    await close(api, session_id)


async def test_a_turn_no_engine_runs_takes_its_own_usage_on_its_row_and_never_its_work_s(
    sessions_takeover_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = sessions_takeover_stack
    api = person(stack, uniq)
    script = {
        "worded_work": "after",
        "lose_worker_at": "background.finished",
        "drop_turn_at_loss": True,
        "attach_state": "idle",
    }
    session_id = await opened(api, await template(api, uniq, kind_settings=script))
    await api.post(f"/api/sessions/{session_id}/input", json={"text": "lost after its work"})
    respawn_after_the_engine_ended_it(stack)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    own, worked = await events_named(api, session_id, "usage")
    assert (own["turn"], "work_id" in own) == (1, False)
    assert (worked["turn"], worked["data"]["input_tokens"]) == (1, WORK_TOKENS)
    assert worked["work_id"]
    row = await turn_row(api, session_id, 1, ended=True)
    # The turn's own usage, one token each way, beside its work's, added at the work's own write.
    own_and_work = 1 + WORK_TOKENS
    assert (row["inputTokens"], row["outputTokens"]) == (own_and_work, own_and_work), row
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
    # The next holder finds the compute the lost worker ran asleep: the engine is gone with it.
    await lose_the_holder(sessions_takeover_stack, session_id)
    ended = await event(api, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
    assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    lost = f"call {call_id} was lost with its worker"
    result = await event(api, session_id, "bridge.result")
    assert result["data"] == {"call_id": call_id, "name": "e2e_sleep", "ok": False, "error": lost}
    assert result["turn"] == 1

    row = await turn_row(api, session_id, 1, ended=True)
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
    api = key.api(stack.base_url())
    session_id = await opened(api, await template(api, uniq, kind_settings={"hold": True}))
    await hold_released(stack, session_id)
    assert (await api.post(f"/api/sessions/{session_id}/input", json={"text": "held"}))["turn"] == 1
    await event(api, session_id, "turn.started")
    # The holding replica stalls past its lease; the other replica's walk takes the session over.
    holder = await holding_process(stack, session_id)
    other = key.api(stack.base_url(port_beside(stack, holder)))
    stack.freeze(holder)
    try:
        ended = await event(other, session_id, "turn.ended", deadline=TAKE_OVER_DEADLINE)
        assert ended["data"] == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    finally:
        stack.thaw(holder)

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
