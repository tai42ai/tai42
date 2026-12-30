"""The session and its actor on a REAL Postgres and Redis: the open, a turn, the stop, the close and the expiry."""

from __future__ import annotations

import asyncio
import contextvars
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    BackgroundFinishedEvent,
    HoldEnded,
    MessageDeltaEvent,
    MessageText,
    ReasoningDeltaEvent,
    SessionRuntime,
    WorkFinished,
)
from tai42_contract.sessions import SessionRecord
from tai42_kit.sandbox import ProviderRef
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import STAYS_CLEAR_S, WAIT_TIMEOUT_S, park_until, poll_until, wait_reached

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.db import locks as db_locks
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.errors import ConflictError, NotFoundError
from tai42_skeleton.operations.sessions import (
    close_session,
    delete_agent,
    get_agent,
    get_session,
    list_sessions,
    open_session,
    rename_agent,
    rewind_session,
    session_open,
    stop_session,
)
from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.held import HeldSession, HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, stop_holders
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.queue import pending_commands
from tai42_skeleton.sessions.store import count_open_sessions_of_agent, read_record
from tai42_skeleton.sessions.streams import wake_holder

from .._fakes.advisory_locks import FakeAdvisoryLocks
from .._store_sql import execute_store_sql
from .conftest import (
    DESTROY_FAILURE,
    LISTENER_LOST,
    OWN_KEY_DISABLED,
    OWN_KEY_UNBOUND,
    SessionWorld,
    attached_frames,
    before_the_release,
    call_held_between,
    commands_taken_and_done,
    commands_taken_by,
    deltas_published,
    holder_failures,
    holder_lost,
    listener_fails,
    listener_released,
    moment_past,
    notifications_on_the_real_redis,
    own_key_unbound,
    owner_notices,
    pending_fails,
    raised_after_failure,
    release_outcomes,
    taken_by_the_next_holder,
    walked,
)

pytestmark = pytest.mark.integration

#: The record's fields a sandbox profile gives at the open.
_SNAPSHOT = {"sandbox_profile", "network", "cpu", "memory_mb", "disk_class", "idle_seconds"}


async def test_an_open_creates_builds_and_opens_on_the_holder(world: SessionWorld) -> None:
    session_id = await world.opened()
    assert await world.state(session_id) == "idle"
    assert world.sandbox.created_keys == [session_id]
    assert world.kind.calls[0] == "build 1 after []"
    detail = await get_session(session_id)
    assert detail["compute"] == "running"
    assert detail["usage"] == {"turns": 0, "input_tokens": None, "output_tokens": None, "cost_usd": None}
    listing = await list_sessions()
    assert session_id in [item["id"] for item in listing["items"]]


async def test_an_open_snapshots_its_template_s_profile_and_a_later_edit_reaches_the_next_open_alone(
    world: SessionWorld,
) -> None:
    world.sandbox.offers_disk_classes = world.sandbox.offers_caps = True
    limits = {"network": "internal", "cpu": 0.5, "memory_mb": 512, "disk_class": "fast-block", "idle_seconds": 90}
    profile = await world.sandbox_profile(**limits)
    agent = await world.agent_under(profile)
    first = str((await open_session(agent=agent))["id"])
    await world.until_event(first, "session.opened")
    await execute_store_sql("UPDATE sandbox_profiles SET idle_seconds = 120 WHERE name = %s", (profile,))
    second = str((await open_session(agent=agent))["id"])
    await world.until_event(second, "session.opened")
    first_record, second_record = await read_record(first), await read_record(second)
    assert first_record is not None
    assert second_record is not None
    assert first_record.model_dump(include=_SNAPSHOT) == {"sandbox_profile": profile, **limits}
    assert second_record.model_dump(include=_SNAPSHOT) == {"sandbox_profile": profile, **limits, "idle_seconds": 120}


async def test_an_open_of_a_template_naming_no_profile_snapshots_the_default(world: SessionWorld) -> None:
    record = await read_record(await world.opened())
    assert record is not None
    assert record.model_dump(include=_SNAPSHOT) == {
        "sandbox_profile": "default",
        "network": "egress",
        "cpu": None,
        "memory_mb": None,
        "disk_class": None,
        "idle_seconds": 1800,
    }


async def test_an_open_under_a_deleted_profile_is_refused_and_writes_no_record(world: SessionWorld) -> None:
    profile = await world.sandbox_profile()
    agent = await world.agent_under(profile)
    await execute_store_sql("DELETE FROM sandbox_profiles WHERE name = %s", (profile,))
    with pytest.raises(NotFoundError, match=rf"^sandbox profile {profile} does not exist \(deleted\)$"):
        await open_session(agent=agent)
    assert await count_open_sessions_of_agent(agent) == 0


async def test_an_open_with_a_disk_class_on_a_provider_offering_none_fails_create_refused(world: SessionWorld) -> None:
    view = await open_session(agent=await world.agent_under(await world.sandbox_profile(disk_class="fast-block")))
    session_id = str(view["id"])
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {
        "code": "create_refused",
        "message": "this provider runs one disk class; a disk class is not a facet it can honour",
    }
    assert world.sandbox.created_keys == []


async def test_an_input_runs_one_turn_and_its_row_carries_the_kind_usage(world: SessionWorld) -> None:
    session_id = await world.opened()
    accepted = await world.send(session_id, "hi")
    assert accepted["turn"] == 1
    await world.until_event(session_id, "turn.ended")
    names = await world.event_names(session_id)
    assert names[names.index("turn.started") :] == ["turn.started", "message.final", "usage", "turn.ended"]
    assert "message.delta" not in names
    detail = await get_session(session_id)
    assert detail["usage"] == {"turns": 1, "input_tokens": 3, "output_tokens": 5, "cost_usd": 0.25}
    assert detail["state"] == "idle"
    assert "place" in world.kind.calls
    assert "start" in world.kind.calls


async def test_a_reasoning_delta_reaches_the_live_stream_alone_with_no_seq_and_no_log_row(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    published = deltas_published(monkeypatch)

    await world.runtime.work("w1").emit(ReasoningDeltaEvent(frame_id="fw-thinking", data=MessageText(text="weighing")))

    assert [(delta.event, delta.seq, delta.turn, delta.data) for delta in published] == [
        ("reasoning.delta", None, 1, {"text": "weighing"})
    ]
    assert "reasoning.delta" not in await world.event_names(session_id)


async def test_an_input_while_a_turn_runs_queues_and_runs_after_it(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.hold_turn.clear()
    first = await world.send(session_id, "one")
    second = await world.send(session_id, "two")
    assert (first["turn"], second["turn"]) == (1, None)
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended", count=2)
    started = await world.events_named(session_id, "turn.started")
    assert [event.turn for event in started] == [1, 2]
    assert (await world.event_names(session_id)).count("input.queued") == 1


async def test_an_input_written_while_the_engine_goes_down_after_a_turn_is_answered_queued_and_starts_after_it(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    world.kind.hold_shutdown.clear()
    await world.send(session_id, "one")
    await world.until_kind_called("shutdown")
    holder, _ = _HOLDERS[session_id]
    second = await asyncio.wait_for(world.send(session_id, "two"), timeout=WAIT_TIMEOUT_S)
    assert second["turn"] is None
    (queued,) = await world.until_event(session_id, "input.queued")
    assert queued.data["input_id"] == second["input_id"]
    await asyncio.sleep(STAYS_CLEAR_S)
    assert "turn two" not in world.kind.calls
    assert (holder.held.turn, holder.held.engine_up) == (None, True)
    world.kind.hold_shutdown.set()
    await world.until_event(session_id, "turn.ended", count=2)
    started = await world.events_named(session_id, "turn.started")
    assert (started[-1].turn, started[-1].data["input_id"]) == (2, second["input_id"])
    await world.released(session_id)
    calls = world.kind.calls
    assert calls[calls.index("turn one") :] == ["turn one", "shutdown", "start", "place", "turn two", "shutdown"]
    assert holder.held.engine_up is False


async def test_the_last_open_work_s_end_with_no_turn_running_brings_the_engine_down_before_the_release(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    holder, _ = _HOLDERS[session_id]
    assert "shutdown" not in world.kind.calls
    assert holder.held.engine_up is True
    finished = BackgroundFinishedEvent(frame_id="fw1", data=WorkFinished(work_id="w1", ok=True, result="done"))
    await world.runtime.work("w1").emit(finished)
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == 1
    assert holder.held.engine_up is False


async def test_an_open_work_s_delta_through_a_hold_ended_with_the_work_open_is_refused_and_never_published(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    holder, _ = _HOLDERS[session_id]
    published = deltas_published(monkeypatch)
    await stop_holders()
    assert "w1" in holder.held.record.open_work
    with pytest.raises(HoldEnded, match=rf"^the hold on session {session_id} has ended$") as refused:
        await world.runtime.work("w1").emit(MessageDeltaEvent(frame_id="fw1", data=MessageText(text="late")))
    assert isinstance(refused.value.__cause__, HoldEndedError)
    assert published == []


async def test_a_stop_ends_the_running_turn_stopped(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.hold_turn.clear()
    await world.send(session_id, "long")
    assert await stop_session(session_id) == {"turn": 1}
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert "interrupt" in world.kind.calls


async def test_a_stop_with_no_turn_is_refused(world: SessionWorld) -> None:
    session_id = await world.opened()
    with pytest.raises(ConflictError, match="no turn is running or waiting"):
        await stop_session(session_id)


async def test_a_close_removes_the_disks_runs_the_kind_remove_and_refuses_later_inputs(world: SessionWorld) -> None:
    session_id = await world.opened()
    view = await close_session(session_id)
    assert view["id"] == session_id
    (closed,) = await world.until_event(session_id, "session.closed")
    assert closed.data == {"by": view["owner"], "forced": False}
    assert await world.state(session_id) == "closed"
    assert world.kind.removed == [session_id]
    assert session_id in world.sandbox.destroyed
    assert session_id in world.sandbox.removed
    with pytest.raises(ConflictError, match=f"session {session_id} is closed"):
        await world.send(session_id, "late")


async def test_a_template_with_open_sessions_is_neither_renamed_nor_deleted(world: SessionWorld) -> None:
    session_id = await world.opened()
    renamed = f"{world.agent}-renamed"
    with pytest.raises(ConflictError, match=f"^agent {world.agent} has 1 open sessions$"):
        await rename_agent(world.agent, renamed)
    with pytest.raises(ConflictError, match=f"^agent {world.agent} has 1 open sessions$"):
        await delete_agent(world.agent)
    assert (await get_agent(world.agent))["name"] == world.agent
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    assert (await rename_agent(world.agent, renamed))["name"] == renamed
    assert await delete_agent(renamed) == {"name": renamed}


async def test_a_delete_meeting_an_open_between_its_template_read_and_its_insert_counts_the_new_session(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reading = asyncio.Event()
    read_released = asyncio.Event()
    held_limits = call_held_between(reading, read_released, session_open.effective_limits)
    monkeypatch.setattr(session_open, "effective_limits", held_limits)
    locks = FakeAdvisoryLocks()
    monkeypatch.setattr(db_locks, "pinned_connection", locks.pinned_connection)
    opener = asyncio.create_task(open_session(agent=world.agent))
    await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)
    deleter = asyncio.create_task(delete_agent(world.agent))
    await wait_reached(locks.contended, "the delete waiting on the open's template lock")
    assert not deleter.done()
    read_released.set()
    view = await asyncio.wait_for(opener, timeout=WAIT_TIMEOUT_S)
    with pytest.raises(ConflictError, match=f"agent {world.agent} has 1 open sessions"):
        await asyncio.wait_for(deleter, timeout=WAIT_TIMEOUT_S)
    await world.until_event(view["id"], "session.opened")


async def test_a_session_past_its_deadline_reads_expired_and_refuses_an_input(world: SessionWorld) -> None:
    session_id = await world.opened()
    async with skeleton_transaction() as conn:
        await conn.execute(
            "UPDATE sessions SET expires_at = %s WHERE id = %s", (datetime.now(UTC) - timedelta(seconds=1), session_id)
        )
    assert (await get_session(session_id))["state"] == "expired"
    with pytest.raises(ConflictError, match=f"session {session_id} expired at"):
        await world.send(session_id, "late")


async def test_a_rewind_names_a_turn_the_session_ran(world: SessionWorld) -> None:
    session_id = await world.opened()
    with pytest.raises(Exception, match=f"session {session_id} has no turn 1"):
        await rewind_session(session_id, turn=1)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    await rewind_session(session_id, turn=1)
    (rewound,) = await world.until_event(session_id, "session.rewound")
    assert rewound.data == {"turn": 1, "files_restored": True}


async def test_a_kind_s_failure_in_its_rewind_fails_the_session_and_leaves_the_rewind_done_unapplied(
    world: SessionWorld,
) -> None:
    session_id = await world.opened_with_a_turn()
    world.kind.rewind_fails = ("engine_state_lost", "x")
    await rewind_session(session_id, turn=1)
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {"code": "engine_state_lost", "message": "x"}
    await world.until_destroyed(session_id)
    await world.released(session_id)
    assert "rewind fail written" in world.kind.calls
    names = await world.event_names(session_id)
    assert "session.rewound" not in names
    assert "error" not in names
    assert await commands_taken_and_done(session_id, "rewind") == [(True, True)]
    assert await world.state(session_id) == "failed"


async def test_a_kind_s_failure_at_an_input_s_start_whose_destroy_fails_drops_the_input_once_and_runs_no_turn(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_fails = ("engine_auth", "x")
    world.sandbox.failing_destroys = 1
    await world.send(session_id, "hello")
    await world.until_holder_failed(caplog, session_id)
    (failure,) = holder_failures(caplog, session_id)
    assert str(failure) == DESTROY_FAILURE
    assert world.sandbox.failing_destroys == 0
    events = await world.events(session_id)
    assert [event.data for event in events if event.event == "session.failed"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert [event.data["cause"] for event in events if event.event == "input.dropped"] == ["failed"]
    assert "turn.started" not in [event.event for event in events]
    assert await world.state(session_id) == "failed"


async def test_a_kind_that_fails_its_start_and_then_raises_is_one_failure_and_drops_the_input_once(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_fails = ("engine_auth", "x")
    world.kind.start_raises_after_fail = "after its failure"
    await world.send(session_id, "hello")
    await world.until_event(session_id, "session.failed")
    await world.until_destroyed(session_id)
    await world.released(session_id)
    events = await world.events(session_id)
    assert [event.data for event in events if event.event == "session.failed"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert [event.data["cause"] for event in events if event.event == "input.dropped"] == ["failed"]
    assert "turn.started" not in [event.event for event in events]
    assert "error" not in [event.event for event in events]
    (raised,) = raised_after_failure(caplog, session_id)
    assert "after its failure" in raised


async def test_a_kind_that_fails_its_rewind_and_then_raises_is_one_failure_and_no_refusal(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened_with_a_turn()
    world.kind.rewind_fails = ("engine_state_lost", "x")
    world.kind.rewind_raises_after_fail = "after its failure"
    await rewind_session(session_id, turn=1)
    await world.until_event(session_id, "session.failed")
    await world.until_destroyed(session_id)
    await world.released(session_id)
    events = await world.events(session_id)
    assert [event.data for event in events if event.event == "session.failed"] == [
        {"code": "engine_state_lost", "message": "x"}
    ]
    names = [event.event for event in events]
    assert "session.rewound" not in names
    assert "error" not in names
    assert await commands_taken_and_done(session_id, "rewind") == [(True, True)]
    (raised,) = raised_after_failure(caplog, session_id)
    assert "after its failure" in raised


def _log_at_each_destroy(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, session_id: str) -> list[list[str]]:
    """The session's logged event names as each destroy of its compute begins, one list per destroy."""
    seen: list[list[str]] = []
    destroy = world.sandbox._destroy_compute

    async def destroy_after_reading(provider_ref: ProviderRef) -> bool:
        seen.append(await world.event_names(session_id))
        return await destroy(provider_ref)

    monkeypatch.setattr(world.sandbox, "_destroy_compute", destroy_after_reading)
    return seen


async def test_a_kind_s_failure_at_its_start_is_on_the_record_before_its_compute_is_ended(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_fails = ("engine_auth", "x")
    seen: list[tuple[int, int]] = []
    start = world.kind.start

    async def start_then_read(rt: SessionRuntime) -> None:
        await start(rt)
        failures = (await world.event_names(session_id)).count("session.failed")
        seen.append((len(world.sandbox.destroyed), failures))

    monkeypatch.setattr(world.kind, "start", start_then_read)
    at_destroy = _log_at_each_destroy(world, monkeypatch, session_id)
    await world.send(session_id, "hello")
    await world.until_destroyed(session_id)
    await world.released(session_id)
    assert seen == [(0, 0)]
    assert [names.count("session.failed") for names in at_destroy] == [1]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])


async def test_a_kind_s_failure_with_no_step_in_flight_ends_the_compute_once_and_the_hold_releases(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    holder = held_here(session_id)
    assert holder is not None
    await listener_fails(world)
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == LISTENER_LOST
    await world.released(session_id)
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert holder.held.compute_to_end is False
    assert await world.state(session_id) == "failed"


def _a_kind_s_failure_written_at_the_release(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, *, written_first: str | None = None
) -> tuple[list[asyncio.Task[None]], list[asyncio.Task[dict[str, Any]]]]:
    """The first release of the hold has the kind's ``fail`` written from a task of its own, then runs; that task.

    ``written_first`` is an input sent before the ``fail`` is written; its send.
    """
    failing: list[asyncio.Task[None]] = []
    sending: list[asyncio.Task[dict[str, Any]]] = []
    senders = contextvars.copy_context()

    async def a_fail_before_the_release(released_id: str) -> None:
        if written_first is not None:
            sending.append(asyncio.create_task(world.send(released_id, written_first), context=senders))
            await world.until_input_pending(released_id)
        failing.append(asyncio.create_task(world.runtime.fail("engine_lost", "the listener lost the engine")))
        await poll_until(lambda: all(task.done() for task in failing))

    before_the_release(monkeypatch, a_fail_before_the_release)
    return failing, sending


async def test_a_kind_s_failure_written_while_the_hold_releases_keeps_the_hold_and_is_executed_by_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    failing, _ = _a_kind_s_failure_written_at_the_release(world, monkeypatch)
    await world.send(session_id, "hi")
    holder = held_here(session_id)
    assert holder is not None
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {"code": "engine_lost", "message": "the listener lost the engine"}
    await world.released(session_id)
    (fail,) = failing
    assert fail.exception() is None
    assert held_here(session_id) is None
    names = await world.event_names(session_id)
    assert names[-2:] == ["turn.ended", "session.failed"]
    assert await world.state(session_id) == "failed"
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert await pending_fails(session_id) == []


async def test_a_kind_s_failure_written_while_a_release_keeps_the_hold_is_executed_before_the_next_input_s_turn(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    failing, sending = _a_kind_s_failure_written_at_the_release(world, monkeypatch, written_first="again")
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended", count=2)
    await world.released(session_id)
    (fail,), (send,) = failing, sending
    assert fail.done()
    assert fail.exception() is None
    again = await asyncio.wait_for(send, WAIT_TIMEOUT_S)
    assert again["turn"] is None
    events = await world.events(session_id)
    ends = [(event.event, event.turn) for event in events if event.event in {"turn.ended", "session.failed"}]
    assert ends == [("turn.ended", 1), ("session.failed", 0), ("turn.ended", 2)]
    (queued,) = [event.data for event in events if event.event == "input.queued"]
    assert queued["input_id"] == again["input_id"]
    (failed,) = [event.data for event in events if event.event == "session.failed"]
    assert failed == {"code": "engine_lost", "message": "the listener lost the engine"}
    second = [event.event for event in events].index("session.failed")
    assert [event.turn for event in events[second:] if event.event == "turn.started"] == [2]
    assert await world.state(session_id) == "idle"
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])


async def test_a_kind_s_failure_written_while_the_compute_of_its_first_is_ended_is_executed_before_the_release(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    runtime = world.runtime
    destroy = world.sandbox._destroy_compute
    destroys: list[str] = []

    async def destroy_seen_by_the_listener(provider_ref: ProviderRef) -> bool:
        if not destroys:
            destroys.append(session_id)
            await runtime.fail("engine_lost", "the engine died under the destroy")
        return await destroy(provider_ref)

    monkeypatch.setattr(world.sandbox, "_destroy_compute", destroy_seen_by_the_listener)
    await asyncio.create_task(runtime.fail("engine_lost", "first"))
    await world.released(session_id)
    assert [event.data for event in await world.events_named(session_id, "session.failed")] == [
        {"code": "engine_lost", "message": "first"},
        {"code": "engine_lost", "message": "the engine died under the destroy"},
    ]
    assert await world.state(session_id) == "failed"
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert await pending_fails(session_id) == []


async def _failed_from_a_start_listener(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, *, before_start_returns: bool
) -> tuple[str, list[list[str]]]:
    """An input whose engine start has the kind's listener fail the session: the session's id, the log at each destroy.

    The hold has released and the session's held view ends with no compute's end still owed.
    """
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_fails_from_a_listener = LISTENER_LOST
    world.kind.listener_runs_before_the_call_returns = before_start_returns
    holders: list[Holder | None] = []
    start = world.kind.start

    async def start_seen_by_its_holder(rt: SessionRuntime) -> None:
        holders.append(held_here(session_id))
        await start(rt)

    monkeypatch.setattr(world.kind, "start", start_seen_by_its_holder)
    at_destroy = _log_at_each_destroy(world, monkeypatch, session_id)
    await world.send(session_id, "hello")
    await world.until_event(session_id, "session.failed")
    await world.released(session_id)
    await asyncio.gather(*world.kind.listeners)
    (holder,) = holders
    assert holder is not None
    assert holder.held.compute_to_end is False
    return session_id, at_destroy


async def _failed_once_with_its_input_dropped_and_no_turn(world: SessionWorld, session_id: str) -> None:
    events = await world.events(session_id)
    assert [event.data for event in events if event.event == "session.failed"] == [LISTENER_LOST]
    assert [event.data["cause"] for event in events if event.event == "input.dropped"] == ["failed"]
    assert "turn.started" not in [event.event for event in events]
    assert not [call for call in world.kind.calls if call.startswith("turn ")]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    assert await world.state(session_id) == "failed"


async def test_a_kind_s_failure_its_listener_writes_while_its_start_runs_drops_the_input_and_runs_no_turn(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, at_destroy = await _failed_from_a_start_listener(world, monkeypatch, before_start_returns=True)
    await _failed_once_with_its_input_dropped_and_no_turn(world, session_id)
    assert "place" not in world.kind.calls
    assert [names.count("session.failed") for names in at_destroy] == [1]


async def test_a_kind_s_failure_its_listener_writes_after_its_start_returned_drops_the_input_and_runs_no_turn(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolve = turns.resolve_credentials

    async def resolve_once_the_listener_wrote(held: HeldSession, identity: Any) -> None:
        await listener_released(world)
        await resolve(held, identity)

    world.kind.hold_listener.clear()
    monkeypatch.setattr(turns, "resolve_credentials", resolve_once_the_listener_wrote)
    session_id, at_destroy = await _failed_from_a_start_listener(world, monkeypatch, before_start_returns=False)
    await _failed_once_with_its_input_dropped_and_no_turn(world, session_id)
    assert "place" in world.kind.calls
    assert [names.count("session.failed") for names in at_destroy] == [1]


async def test_a_kind_s_failure_written_while_a_turn_runs_is_executed_after_the_turn_s_end_and_then_ends_the_compute(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    at_destroy = _log_at_each_destroy(world, monkeypatch, session_id)
    await world.turn_held(session_id, "hello")
    await listener_fails(world)

    await asyncio.sleep(STAYS_CLEAR_S)
    assert "session.failed" not in await world.event_names(session_id)
    assert world.sandbox.destroyed == []
    assert await world.state(session_id) == "running"
    world.kind.hold_turn.set()
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == LISTENER_LOST
    await world.released(session_id)
    names = await world.event_names(session_id)
    assert names[names.index("turn.started") :] == [
        "turn.started",
        "message.final",
        "usage",
        "turn.ended",
        "session.failed",
    ]
    assert (world.sandbox.destroyed, world.sandbox.removed) == ([session_id], [])
    (destroyed_after,) = at_destroy
    assert destroyed_after[-2:] == ["turn.ended", "session.failed"]
    assert await world.state(session_id) == "failed"


async def test_the_owner_s_close_of_a_failed_session_whose_destroy_keeps_failing_is_taken_and_left_closing(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_fails = ("engine_auth", "x")
    world.sandbox.failing_destroys = 1_000
    await world.send(session_id, "hello")
    await world.until_holder_failed(caplog, session_id)
    await close_session(session_id)
    await taken_by_the_next_holder(session_id)
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "close_failed", "message": DESTROY_FAILURE}
    await world.released(session_id)
    assert await world.state(session_id) == "closing"
    (failure,) = holder_failures(caplog, session_id)
    assert str(failure) == DESTROY_FAILURE
    assert await commands_taken_and_done(session_id, "close") == [(True, False)]


async def test_an_input_whose_turn_ran_before_its_wake_was_published_answers_its_turn_and_never_reads_queued(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    wake_released = asyncio.Event()

    async def held_wake(woken: str, command_id: int) -> None:
        assert await hold_and_serve(woken) is not None
        await park_until(wake_released)
        await wake_holder(woken, command_id)

    monkeypatch.setattr(writes, "wake_holder", held_wake)
    sent = asyncio.create_task(world.send(session_id, "hi"))
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    wake_released.set()
    accepted = await asyncio.wait_for(sent, timeout=WAIT_TIMEOUT_S)
    assert accepted["turn"] == 1
    names = await world.event_names(session_id)
    assert "input.queued" not in names


async def test_an_input_whose_own_command_the_holder_already_runs_waits_through_it_and_answers_its_turn(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    assert held_here(session_id) is not None
    reading = asyncio.Event()
    read_released = asyncio.Event()
    held_read = call_held_between(reading, read_released, turns.read_input)

    async def wake_then_wait_for_the_input_s_act(woken: str, command_id: int) -> None:
        await wake_holder(woken, command_id)
        await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)

    monkeypatch.setattr(turns, "read_input", held_read)
    monkeypatch.setattr(writes, "wake_holder", wake_then_wait_for_the_input_s_act)
    sent = asyncio.create_task(world.send(session_id, "hi"))
    await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)
    await asyncio.sleep(0.5)
    assert not sent.done()
    read_released.set()
    accepted = await asyncio.wait_for(sent, timeout=WAIT_TIMEOUT_S)
    assert accepted["turn"] == 1
    await world.until_event(session_id, "turn.ended")
    assert "input.queued" not in await world.event_names(session_id)


async def test_the_holder_releases_when_the_queue_is_empty(world: SessionWorld) -> None:
    session_id = await world.opened()

    await world.released(session_id)


async def test_an_attach_replays_the_log_then_reads_the_live_stream(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    frames = await attached_frames(session_id)
    names = [frame["event"] for frame in frames]
    assert names[0] == "session.opened"
    assert names.index("turn.started") < names.index("message.final") < names.index("turn.ended")
    seqs = [frame["seq"] for frame in frames]
    assert seqs == sorted(seqs)
    later = await attached_frames(session_id, after=seqs[2])
    assert [frame["seq"] for frame in later] == seqs[3:]


async def test_a_closed_session_s_attach_replays_and_ends(world: SessionWorld) -> None:
    session_id = await world.opened()
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    frames = await attached_frames(session_id)
    assert frames[-1]["event"] == "session.closed"


async def test_a_resume_point_the_log_does_not_hold_is_refused(world: SessionWorld) -> None:
    from tai42_skeleton.sessions.attach import AttachRefusedError, parse_last_event_id

    session_id = await world.opened()
    assert await parse_last_event_id(session_id, None) == 0
    assert await parse_last_event_id(session_id, "1") == 1
    with pytest.raises(AttachRefusedError, match=r"^Last-Event-ID is not a sequence number$"):
        await parse_last_event_id(session_id, "x")
    with pytest.raises(AttachRefusedError, match=r"^Last-Event-ID 999 is not in this session's log$"):
        await parse_last_event_id(session_id, "999")


async def test_the_walk_expires_a_session_past_its_deadline_then_removes_it(world: SessionWorld) -> None:

    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    (expired,) = await world.until_event(session_id, "session.expired")
    assert expired.data["cause"] == "lifetime"
    assert await world.state(session_id) == "expired"
    assert "shutdown" in world.kind.calls
    await world.released(session_id)
    await moment_past(session_id, "removal_at")
    await moment_past(session_id, "idle")
    await walked(session_id)
    await world.until_removed(session_id)
    assert world.kind.removed == [session_id]


async def test_the_walk_sleeps_an_idle_session_and_an_input_wakes_it(world: SessionWorld) -> None:

    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "idle")
    await walked(session_id)
    await world.until_event(session_id, "session.asleep")
    assert (await get_session(session_id))["compute"] == "asleep"
    await world.released(session_id)
    await world.send(session_id, "again")
    await world.until_event(session_id, "session.woke")
    await world.until_event(session_id, "turn.ended")


async def test_an_input_that_wakes_a_compute_slept_under_its_holder_starts_the_engine_on_it(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "one")
    await world.until_event(session_id, "turn.ended")
    record = await read_record(session_id)
    assert record is not None
    assert record.sandbox_session_id is not None
    await world.sandbox.sleep_session(record.sandbox_session_id)
    await world.send(session_id, "two")
    await world.until_event(session_id, "turn.ended", count=2)
    assert len(await world.events_named(session_id, "session.woke")) == 1
    assert world.kind.calls.count("start") == 2


async def _listed_while_held(session_id: str) -> SessionRecord:
    """The session as a walk listed it while a holder held it, that holder released since."""
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None
    return record.model_copy(
        update={"holder": "a-holder-released-since", "lease_until": datetime.now(UTC) + timedelta(seconds=30)}
    )


async def test_the_walk_whose_listing_saw_a_holder_takes_the_released_session_to_execute_its_expire(
    world: SessionWorld,
) -> None:
    from tai42_skeleton.sessions.reaper import walk_session

    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walk_session(await _listed_while_held(session_id), datetime.now(UTC))
    (expired,) = await world.until_event(session_id, "session.expired")
    assert expired.data["cause"] == "lifetime"
    await world.released(session_id)
    assert await pending_commands(session_id) == []


async def test_the_walk_whose_listing_saw_a_holder_takes_the_released_session_to_execute_its_sleep(
    world: SessionWorld,
) -> None:
    from tai42_skeleton.sessions.reaper import walk_session

    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "idle")
    await walk_session(await _listed_while_held(session_id), datetime.now(UTC))
    await world.until_event(session_id, "session.asleep")
    assert (await get_session(session_id))["compute"] == "asleep"
    await world.released(session_id)
    assert await pending_commands(session_id) == []


async def test_the_walk_whose_listing_saw_a_holder_takes_the_released_session_to_execute_its_remove(
    world: SessionWorld,
) -> None:
    from tai42_skeleton.sessions.reaper import walk_session

    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await moment_past(session_id, "removal_at")
    await moment_past(session_id, "idle")
    await walk_session(await _listed_while_held(session_id), datetime.now(UTC))
    await world.until_removed(session_id)
    assert world.kind.removed == [session_id]


async def test_a_version_move_rebuilds_on_the_new_version(world: SessionWorld) -> None:
    from tai42_contract.sessions import AgentTemplateBody

    from tai42_skeleton.operations.sessions import move_session_version
    from tai42_skeleton.sessions.template_store import agent_template_store

    session_id = await world.opened()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    await world.idle(session_id)
    await move_session_version(session_id)
    (moved,) = await world.until_event(session_id, "session.agent_version")
    assert moved.data == {"from": 1, "to": 2}
    assert "build 2 after [1]" in world.kind.calls


async def test_a_failed_keep_running_session_moved_to_another_version_starts_its_engine_at_its_next_turn(
    world: SessionWorld,
) -> None:
    from tai42_contract.sessions import AgentTemplateBody

    from tai42_skeleton.operations.sessions import move_session_version
    from tai42_skeleton.sessions.template_store import agent_template_store

    session_id = await world.kept_running_then_failed()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    starts = world.kind.calls.count("start")
    await move_session_version(session_id)
    await world.until_event(session_id, "session.agent_version")
    await world.released(session_id)
    assert world.kind.calls.count("start") == starts
    assert await world.state(session_id) == "failed"
    world.kind.start_raises = None
    await world.send(session_id, "again")
    await world.until_event(session_id, "turn.ended", count=2)
    await world.idle(session_id)
    assert world.kind.calls.count("start") == starts + 1
    holder = held_here(session_id)
    assert holder is not None
    assert holder.held.engine_up
    assert (await world.event_names(session_id)).count("session.failed") == 1


async def test_a_rewind_of_a_failed_keep_running_session_brings_the_engine_down_after_it(world: SessionWorld) -> None:
    session_id = await world.kept_running_then_failed()
    world.kind.start_raises = None
    shutdowns = world.kind.calls.count("shutdown")
    await rewind_session(session_id, turn=1)
    await world.until_event(session_id, "session.rewound")
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == shutdowns + 1
    assert await world.state(session_id) == "failed"


async def test_a_version_move_whose_holder_read_cannot_bind_the_session_s_identity_is_refused_unapplied(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.sessions import AgentTemplateBody

    from tai42_skeleton.operations.sessions import move_session_version
    from tai42_skeleton.sessions.template_store import agent_template_store

    session_id = await world.opened()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    await world.idle(session_id)
    own_key_unbound(monkeypatch)
    await move_session_version(session_id)
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "agent_version_refused", "message": OWN_KEY_UNBOUND}
    assert "session.agent_version" not in await world.event_names(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert (record.agent_version, record.built_version) == (1, 1)


async def test_a_wake_whose_due_build_cannot_bind_the_session_s_identity_fails_build_refused(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.sessions import AgentTemplateBody

    from tai42_skeleton.operations.sessions import move_session_version
    from tai42_skeleton.sessions.actor import build_sources
    from tai42_skeleton.sessions.template_store import agent_template_store

    session_id = await world.opened()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    await world.idle(session_id)
    world.kind.build_raises = "no disk"
    await move_session_version(session_id)
    await world.until_event(session_id, "session.failed")
    world.kind.build_raises = None

    async def unbound(record: SessionRecord) -> Any:
        raise IdentityBindError(door="engine", cause=OWN_KEY_DISABLED)

    monkeypatch.setattr(build_sources, "bound_session_identity", unbound)
    await world.send(session_id, "hi")
    _, refused = await world.until_event(session_id, "session.failed", count=2)
    assert refused.data == {"code": "build_refused", "message": OWN_KEY_UNBOUND}
    (dropped,) = await world.until_event(session_id, "input.dropped")
    assert dropped.data["cause"] == "failed"
    assert [call for call in world.kind.calls if call.startswith("build")] == ["build 1 after []", "build 2 after [1]"]


async def test_a_failing_build_fails_the_open_under_its_code(world: SessionWorld) -> None:
    world.kind.build_raises = "no disk"
    view = await open_session(agent=world.agent)
    (failed,) = await world.until_event(view["id"], "session.failed")
    assert failed.data == {"code": "open_failed", "message": "no disk"}
    assert await world.state(view["id"]) == "failed"


async def test_an_open_whose_own_identity_cannot_be_bound_refuses_its_build_with_the_engine_door_s_bind_text(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    own_key_unbound(monkeypatch)
    view = await open_session(agent=world.agent)
    (failed,) = await world.until_event(view["id"], "session.failed")
    assert failed.data == {"code": "build_refused", "message": OWN_KEY_UNBOUND}
    assert "session.opened" not in await world.event_names(view["id"])
    assert not any(call.startswith("build") for call in world.kind.calls)


async def test_a_failing_start_drops_the_input_and_fails_the_session(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.start_raises = "engine down"
    await world.send(session_id, "hi")
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {"code": "start_failed", "message": "engine down"}
    (dropped,) = await world.until_event(session_id, "input.dropped")
    assert dropped.data["cause"] == "failed"
    assert "turn.started" not in await world.event_names(session_id)


async def test_a_forced_close_stops_the_running_turn(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.hold_turn.clear()
    await world.send(session_id, "long")
    await close_session(session_id, force=True)
    (closed,) = await world.until_event(session_id, "session.closed")
    assert closed.data["forced"] is True
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True


async def test_an_expire_whose_notification_write_fails_is_ended_by_the_next_walk_with_one_notification(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def walk() -> None:
        await walked(session_id)

    world.kind.shutdown_failure = "the engine did not stop"
    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    # The feed's Redis refuses the connection: the notification's write fails on the real write path.
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://127.0.0.1:1/0")
    reset_all_settings()
    await walk()
    (refused,) = await world.until_event(session_id, "error")
    assert (refused.turn, refused.data["code"]) == (0, "expire_failed")
    await world.released(session_id)
    names = await world.event_names(session_id)
    assert "kind.shutdown_failed" not in names
    assert "session.expired" not in names

    notifications_on_the_real_redis(monkeypatch)
    await walk()
    await world.until_event(session_id, "session.expired")
    names = await world.event_names(session_id)
    assert names.count("kind.shutdown_failed") == 1
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    assert names.count("error") == 1
    record = await read_record(session_id)
    assert record is not None
    (notice,) = await owner_notices(session_id)
    assert notice.startswith(f"Your session {session_id} ({record.agent}) has ended;")


async def test_an_expire_whose_holder_was_lost_after_the_sleep_is_ended_by_the_next_walk_with_no_shutdown(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:

    from tai42_skeleton.sessions.actor.compute import compute_state

    async def walk() -> None:
        await walked(session_id)

    slept = world.sandbox.sleep_session
    asleep = asyncio.Event()

    async def sleep_then_wait_to_be_lost(sandbox_session_id: str) -> None:
        await slept(sandbox_session_id)
        if not asleep.is_set():
            asleep.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(world.sandbox, "sleep_session", sleep_then_wait_to_be_lost)
    notifications_on_the_real_redis(monkeypatch)
    world.kind.shutdown_failure = "the engine did not stop"
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await moment_past(session_id, "expires_at")
    await walk()
    await asyncio.wait_for(asleep.wait(), timeout=WAIT_TIMEOUT_S)
    # The holder is lost once the kit's sleep returned, before its write: its task ended, its lease lapsed.
    await holder_lost(session_id)
    record = await read_record(session_id)
    assert record is not None
    names = await world.event_names(session_id)
    assert (names.count("kind.shutdown_failed"), "session.expired" in names) == (1, False)
    assert await compute_state(record.sandbox_session_id) == "asleep"
    assert world.kind.calls.count("shutdown") == shutdowns + 1

    await walk()
    await world.until_event(session_id, "session.expired")
    names = await world.event_names(session_id)
    assert (names.count("kind.shutdown_failed"), names.count("session.expired")) == (1, 1)
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    assert world.kind.calls.count("shutdown") == shutdowns + 1
    record = await read_record(session_id)
    assert record is not None
    assert record.state == "expired"
    assert await compute_state(record.sandbox_session_id) == "asleep"
    (notice,) = await owner_notices(session_id)
    assert notice.startswith(f"Your session {session_id} ({record.agent}) has ended;")


async def test_a_close_whose_destroy_failed_is_left_to_the_next_walk_and_never_run_again_on_its_hold(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:

    notifications_on_the_real_redis(monkeypatch)
    world.kind.shutdown_failure = "the engine did not stop"
    world.sandbox.failing_destroys = 1_000
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await close_session(session_id)
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "close_failed", "message": DESTROY_FAILURE}
    await world.released(session_id)
    names = await world.event_names(session_id)
    assert (names.count("kind.shutdown_failed"), names.count("error"), "session.closed" in names) == (1, 1, False)
    assert world.kind.calls.count("shutdown") == shutdowns + 1
    assert await world.state(session_id) == "closing"

    # The next walk's holder runs the taken close again: the compute still up at the ledger, the shutdown called again.
    await walked(session_id)
    await world.until_event(session_id, "error", count=2)
    await world.released(session_id)
    names = await world.event_names(session_id)
    assert (names.count("kind.shutdown_failed"), names.count("error")) == (1, 2)
    assert world.kind.calls.count("shutdown") == shutdowns + 2


async def test_a_close_whose_destroy_failed_after_the_compute_went_down_is_completed_by_the_walk_with_no_shutdown(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:

    notifications_on_the_real_redis(monkeypatch)
    world.kind.shutdown_failure = "the engine did not stop"
    world.sandbox.failing_destroys = 1
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await close_session(session_id)
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "close_failed", "message": DESTROY_FAILURE}
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == shutdowns + 1

    # The ledger's recovery finds the compute the failed destroy ended, before the next walk.
    await world.sandbox.recover_orphans()
    detail = await get_session(session_id)
    assert (detail["state"], detail["compute"], detail["compute_cause"]) == ("closing", "asleep", "recovered")
    await walked(session_id)
    await world.until_event(session_id, "session.closed")
    await world.released(session_id)

    assert world.kind.calls.count("shutdown") == shutdowns + 1
    names = await world.event_names(session_id)
    assert (names.count("kind.shutdown_failed"), names.count("error"), names.count("session.closed")) == (1, 1, 1)
    assert names.index("kind.shutdown_failed") < names.index("error") < names.index("session.closed")
    assert await world.state(session_id) == "closed"
    assert session_id not in world.sandbox.disks
    (notice,) = await owner_notices(session_id)
    assert notice.startswith(f"Your session {session_id} ({world.agent}) was closed;")


async def test_a_command_written_as_the_holder_releases_is_executed_by_that_holder_without_the_walk(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    sending: list[asyncio.Task[dict[str, Any]]] = []
    releasing: list[Holder] = []
    # The sender acts as the test's identity, never the holder's own context.
    senders = contextvars.copy_context()

    async def a_send_before_the_release(released_id: str) -> None:
        holder = held_here(released_id)
        assert holder is not None
        releasing.append(holder)
        sending.append(asyncio.create_task(world.send(released_id, "as it released"), context=senders))
        await world.until_input_pending(released_id)

    before_the_release(monkeypatch, a_send_before_the_release)
    released = release_outcomes(monkeypatch)
    await world.send(session_id, "first")
    await world.until_event(session_id, "turn.ended", count=2)
    assert sending
    await sending[0]
    assert await world.final_texts(session_id) == ["echo: first", "echo: as it released"]
    (holder,) = releasing
    assert released[0] is False
    assert await commands_taken_by(session_id, "input") == [holder.held.token, holder.held.token]
    await world.released(session_id)
