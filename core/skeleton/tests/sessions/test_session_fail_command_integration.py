"""The kind's ``fail`` as a command of the session's queue on a REAL Postgres and Redis: executed at the exit of the
kind call it lands in, in the write that would start a turn, and committed with its ``session.failed`` or not at all.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.agent_kinds import HoldEnded, RuntimeRefused, SessionRuntime

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import engine_turns, turns
from tai42_skeleton.sessions.writes import LeaseLostError

from .conftest import (
    ENGINE_ORIGIN,
    LISTENER_LOST,
    SessionWorld,
    holder_failures,
    listener_fails,
    next_holder_executes_the_fail,
    pending_fails,
    taken_by_another_worker,
    the_first_append_of_fails,
)

pytestmark = pytest.mark.integration


def _failing_where_the_reach_is_computed(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """The kind's listener fails the session as ``module`` computes the turn's tool reach: after the last kind call."""
    compute = module.compute_tool_reach

    async def compute_once_failed(*args: Any) -> Any:
        await listener_fails(world)
        return await compute(*args)

    monkeypatch.setattr(module, "compute_tool_reach", compute_once_failed)


def _failing_where_the_credentials_are_placed(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """The kind's listener fails the session as the kind places a turn's credentials: after the placement."""
    place = world.kind.place_credentials

    async def place_while_the_listener_fails(rt: SessionRuntime) -> None:
        await place(rt)
        await listener_fails(world)

    monkeypatch.setattr(world.kind, "place_credentials", place_while_the_listener_fails)


async def _failed_once(world: SessionWorld, session_id: str) -> list[str]:
    """The session failed by the listener once, nothing pending; its logged event names."""
    events = await world.events(session_id)
    assert [event.data for event in events if event.event == "session.failed"] == [LISTENER_LOST]
    assert await pending_fails(session_id) == []
    return [event.event for event in events]


async def test_a_kind_s_failure_its_listener_writes_during_another_member_call_is_executed_at_that_call_s_exit(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    _failing_where_the_credentials_are_placed(world, monkeypatch)
    sent = await world.send(session_id, "hello")
    assert sent["turn"] is None
    await world.until_event(session_id, "session.failed")
    await world.released(session_id)
    names = await _failed_once(world, session_id)
    assert "turn.started" not in names
    assert [event.data["cause"] for event in await world.events_named(session_id, "input.dropped")] == ["failed"]
    assert world.kind.calls.count("place") == 1
    assert not [call for call in world.kind.calls if call.startswith("turn ")]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert await world.state(session_id) == "failed"


async def test_a_kind_s_failure_landing_before_an_input_s_turn_starts_is_executed_in_the_write_of_its_turn_started(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    _failing_where_the_reach_is_computed(world, monkeypatch, turns)
    sent = await world.send(session_id, "hello")
    assert sent["turn"] is None
    await world.until_event(session_id, "session.failed")
    await world.released(session_id)
    names = await _failed_once(world, session_id)
    assert "turn.started" not in names
    assert [event.data["cause"] for event in await world.events_named(session_id, "input.dropped")] == ["failed"]
    assert not [call for call in world.kind.calls if call.startswith("turn ")]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert await world.state(session_id) == "failed"


async def test_a_kind_s_failure_its_listener_writes_while_the_placement_before_an_engine_turn_runs_refuses_the_turn(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    _failing_where_the_credentials_are_placed(world, monkeypatch)
    with pytest.raises(RuntimeRefused, match=r"^session failed \(engine_lost\)$"):
        await runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await world.released(session_id)
    names = await _failed_once(world, session_id)
    assert "turn.started" not in names
    errors = [event.data for event in await world.events_named(session_id, "error")]
    assert errors == [{"code": "engine_turn_refused", "message": "session failed (engine_lost)"}]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])


async def test_a_kind_s_failure_landing_before_an_engine_turn_starts_is_executed_in_the_write_of_its_turn_started(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    _failing_where_the_reach_is_computed(world, monkeypatch, engine_turns)
    with pytest.raises(RuntimeRefused, match=r"^session failed \(engine_lost\)$"):
        await runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await world.released(session_id)
    names = await _failed_once(world, session_id)
    assert "turn.started" not in names
    errors = [event.data for event in await world.events_named(session_id, "error")]
    assert errors == [{"code": "engine_turn_refused", "message": "session failed (engine_lost)"}]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert await world.state(session_id) == "failed"


async def test_a_kind_s_failure_whose_write_fails_leaves_its_row_unexecuted_and_the_next_holder_executes_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened(keep_running=True)
    gone = the_first_append_of_fails(monkeypatch, "session.failed")
    await listener_fails(world)
    await world.until_holder_failed(caplog, session_id)
    assert holder_failures(caplog, session_id) == [gone]
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT taken_at FROM session_commands WHERE session_id = %s AND kind = 'fail'", (session_id,)
        )
        assert await cursor.fetchall() == [(None,)]
    await next_holder_executes_the_fail(world, session_id)
    await world.released(session_id)
    await _failed_once(world, session_id)
    assert await world.state(session_id) == "failed"


def _ending_raising(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, failure: Exception) -> None:
    """``module``'s ending factory ``name`` hands an ending that raises ``failure``."""

    def raising(*args: Any) -> Any:
        async def ending(write: writes.SessionWrite) -> None:
            raise failure

        return ending

    monkeypatch.setattr(module, name, raising)


async def _left_pending_with_no_turn(world: SessionWorld, caplog: pytest.LogCaptureFixture, session_id: str) -> None:
    """The holder ended on the ending's raise; the ``fail`` pending, untaken; no turn and no failure written."""
    await world.until_holder_failed(caplog, session_id)
    (failure,) = holder_failures(caplog, session_id)
    assert str(failure) == "the ending's write failed"
    names = await world.event_names(session_id)
    assert "turn.started" not in names
    assert "session.failed" not in names
    assert await pending_fails(session_id) == [LISTENER_LOST]


async def test_a_kind_s_failure_whose_ending_raises_in_an_input_s_turn_write_propagates_and_stays_pending(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    _failing_where_the_reach_is_computed(world, monkeypatch, turns)
    _ending_raising(monkeypatch, turns, "dropping", RuntimeError("the ending's write failed"))
    sent = await world.send(session_id, "hello")
    assert sent["turn"] is None
    await _left_pending_with_no_turn(world, caplog, session_id)
    assert "input.dropped" not in await world.event_names(session_id)


async def test_a_kind_s_failure_whose_ending_raises_in_an_engine_turn_s_write_raises_the_call_as_lost(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    _failing_where_the_reach_is_computed(world, monkeypatch, engine_turns)
    _ending_raising(monkeypatch, engine_turns, "_refused_by_failure", RuntimeError("the ending's write failed"))
    with pytest.raises(HoldEnded, match=r"^engine turn fe1 was lost with its worker$"):
        await runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await _left_pending_with_no_turn(world, caplog, session_id)
    assert "error" not in await world.event_names(session_id)


async def test_a_kind_s_failure_through_a_hold_whose_lease_another_took_is_refused_with_the_lease_s_text(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    await taken_by_another_worker(session_id)
    lost = rf"^the lease on session {session_id} is no longer this holder's$"
    with pytest.raises(HoldEnded, match=lost) as refused:
        await runtime.fail("engine_lost", "the engine broke")
    assert isinstance(refused.value.__cause__, LeaseLostError)
    await world.released(session_id)
    assert await pending_fails(session_id) == []
