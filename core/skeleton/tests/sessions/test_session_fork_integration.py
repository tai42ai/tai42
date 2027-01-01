"""The fork on a REAL Postgres and Redis: the new session opened by the source's holder, every end one write on both,
and a failure the kind writes on the new session: executed by its own hold once the fork is done, else left on its
queue for the session's next holder.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.sandbox import SandboxError
from tai42_contract.sessions import ForkedFrom
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.errors import ConflictError, NotFoundError
from tai42_skeleton.operations.limits.effective import effective_limits
from tai42_skeleton.operations.sessions import close_session, fork_session, open_session, rewind_session
from tai42_skeleton.operations.sessions.session_open import insert_counted
from tai42_skeleton.operations.sessions.session_views import caller
from tai42_skeleton.sandbox_profiles.resolve import resolve_sandbox_profile
from tai42_skeleton.sessions.actor import forking as forking_module
from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor.held import HeldSession, HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, stop_holders
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.pinned_template import template_at
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.writes import SessionWrite

from .._store_sql import execute_store_sql
from .conftest import (
    DESTROY_FAILURE,
    LISTENER_LOST,
    OWN_KEY_UNBOUND,
    SessionWorld,
    hold_ended,
    holder_failures,
    lease_until,
    listener_released,
    listener_written,
    next_holder_executes_the_fail,
    own_key_unbound,
    raised_after_failure,
    taken_by_the_next_holder,
    the_first_append_of_fails,
)

pytestmark = pytest.mark.integration


async def _commands_done(session_id: str) -> bool:
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM session_commands WHERE session_id = %s AND kind = 'fork' AND done_at IS NULL",
            (session_id,),
        )
        (pending,) = await cursor.fetchone()
    return int(pending) == 0


async def test_a_fork_opens_the_new_session_with_the_workspace_and_ends_in_one_write(world: SessionWorld) -> None:
    source = await world.opened_with_a_turn()
    view = await fork_session(source)
    forked = str(view["id"])
    assert view["state"] == "opening"
    assert view["forked_from"] == {"session": source, "turn": None}
    (opened,) = await world.until_event(forked, "session.opened")
    (marked,) = await world.until_event(source, "session.forked")
    assert marked.data == {"session": forked, "turn": None}
    assert opened.data["forked_from"] == {"session": source, "turn": None}
    assert await world.state(forked) == "idle"
    assert world.sandbox.workspace_files(forked)["AGENTS.md"] == b"be brief"
    assert "fork None from egress" in world.kind.calls
    assert "build 1 after [1]" in world.kind.calls
    assert await _commands_done(source)
    record = await read_record(forked)
    assert record is not None
    assert record.agent_version == 1
    assert record.forked_from == ForkedFrom(session=source, turn=None)


async def test_a_fork_leaves_a_deleted_tool_its_template_names_out_of_the_reach(world: SessionWorld) -> None:
    view = await open_session(agent=await world.agent_naming("fork_probe_gone"))
    source = str(view["id"])
    await world.until_event(source, "session.opened")
    forked = str((await fork_session(source))["id"])
    await world.until_event(forked, "session.opened")
    assert await world.kept_reach(forked) == []
    assert await world.state(forked) == "idle"


async def test_a_fork_carries_the_profile_s_values_at_the_fork_not_its_source_s(world: SessionWorld) -> None:
    profile = await world.sandbox_profile(idle_seconds=90)
    source = str((await open_session(agent=await world.agent_under(profile)))["id"])
    await world.until_event(source, "session.opened")
    await execute_store_sql("UPDATE sandbox_profiles SET idle_seconds = 120 WHERE name = %s", (profile,))
    forked = str((await fork_session(source))["id"])
    await world.until_event(forked, "session.opened")
    source_record, forked_record = await read_record(source), await read_record(forked)
    assert source_record is not None
    assert forked_record is not None
    assert (source_record.sandbox_profile, source_record.idle_seconds) == (profile, 90)
    assert (forked_record.sandbox_profile, forked_record.idle_seconds) == (profile, 120)


async def test_a_fork_names_a_turn_the_conversation_holds(world: SessionWorld) -> None:
    source = await world.opened_with_a_turn()
    with pytest.raises(NotFoundError, match=f"^session {source} has no turn 7$"):
        await fork_session(source, turn=7)
    view = await fork_session(source, turn=1)
    assert view["forked_from"] == {"session": source, "turn": 1}
    await world.until_event(str(view["id"]), "session.opened")
    assert "fork 1 from egress" in world.kind.calls


async def test_a_closed_session_is_not_forked(world: SessionWorld) -> None:
    source = await world.opened()
    await close_session(source)
    await world.until_event(source, "session.closed")
    with pytest.raises(ConflictError, match=f"^session {source} is closed$"):
        await fork_session(source)


async def test_a_failing_kind_fork_fails_the_new_session_with_the_source_error_under_one_code(
    world: SessionWorld,
) -> None:
    source = await world.opened_with_a_turn()
    world.kind.fork_raises = "no engine state"
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    (error,) = await world.until_event(source, "error")
    assert failed.data == {"code": "fork_failed", "message": "no engine state"}
    assert error.data == failed.data
    assert await world.state(forked) == "failed"
    names = await world.event_names(source)
    assert "session.forked" not in names
    assert "session.opened" not in await world.event_names(forked)
    assert await _commands_done(source)


async def test_a_fork_whose_own_identity_cannot_be_bound_refuses_its_build_on_both_logs_with_the_engine_door_s_text(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await world.opened_with_a_turn()
    own_key_unbound(monkeypatch)
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    (error,) = await world.until_event(source, "error")
    assert failed.data == {"code": "build_refused", "message": OWN_KEY_UNBOUND}
    assert error.data == failed.data
    assert "session.opened" not in await world.event_names(forked)
    assert "session.forked" not in await world.event_names(source)


async def test_a_keep_running_fork_whose_start_raises_fails_both_logs_under_start_failed(world: SessionWorld) -> None:
    source = await world.opened(keep_running=True)
    world.kind.start_raises = "engine down"
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    assert failed.data == {"code": "start_failed", "message": "engine down"}
    (error,) = await world.until_event(source, "error")
    assert error.data == failed.data


async def test_a_fork_of_a_failed_keep_running_session_starts_no_engine_of_its_source(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await world.kept_running_then_failed()
    build = world.kind.build

    async def build_then_able_to_start(rt: Any, template: Any, previous: Any) -> None:
        # The source is up by the fork's build; the fork's own engine starts after it.
        await build(rt, template, previous)
        world.kind.start_raises = None

    monkeypatch.setattr(world.kind, "build", build_then_able_to_start)
    starts = world.kind.calls.count("start")
    forked = str((await fork_session(source))["id"])
    (marked,) = await world.until_event(source, "session.forked")
    assert marked.data == {"session": forked, "turn": None}
    await world.until_event(forked, "session.opened")
    assert world.kind.calls.count("start") == starts + 1
    assert await world.state(source) == "failed"
    assert (await world.event_names(source)).count("session.failed") == 1


async def test_a_fork_whose_turn_a_rewind_ahead_dropped_is_refused_on_both_logs(world: SessionWorld) -> None:
    source = await world.opened_with_a_turn()
    await world.send(source, "again")
    await world.until_event(source, "turn.ended", count=2)
    await world.idle(source)
    await world.released(source)
    template = await template_at(world.agent, 1)
    async with skeleton_transaction() as conn:
        await conn.execute(
            "INSERT INTO session_commands (session_id, kind, payload) VALUES (%s, 'rewind', '{\"turn\": 1}')",
            (source,),
        )
    forked = await insert_counted(
        limits=await effective_limits(caller()),
        template=template,
        keep_running=False,
        profile=await resolve_sandbox_profile(None, owner=caller()),
        network="egress",
        state_lifetime=None,
        forked_from=ForkedFrom(session=source, turn=2),
    )
    await hold_and_serve(source)
    (failed,) = await world.until_event(forked, "session.failed")
    text = "turn 2 is not in the conversation: dropped by the rewind to 1"
    assert failed.data == {"code": "fork_refused", "message": text}
    (error,) = await world.until_event(source, "error")
    assert error.data == failed.data
    assert world.sandbox.workspace_files(forked) == {}


async def _fork_written_behind_a_released_source(world: SessionWorld) -> tuple[str, str]:
    """A fork the route wrote on the open tier ``egress``, its source's holder not yet running it."""
    source = await world.opened_with_a_turn()
    await world.released(source)
    forked = await insert_counted(
        limits=await effective_limits(caller()),
        template=await template_at(world.agent, 1),
        keep_running=False,
        profile=await resolve_sandbox_profile(None, owner=caller()),
        network="egress",
        state_lifetime=None,
        forked_from=ForkedFrom(session=source, turn=None),
    )
    return source, forked


@pytest.mark.parametrize(
    ("setting", "value", "text"),
    [
        (
            "TAI_SESSIONS_NETWORK_REACH",
            "tools-only",
            "your network reach is platform tools only; agent {agent} asks for network egress",
        ),
        ("TAI_MCP_SANDBOX_EGRESS", "internal", "network egress is above the deployment ceiling internal"),
    ],
)
async def test_a_fork_whose_tier_is_refused_since_its_route_is_refused_by_the_holder_before_the_create(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, setting: str, value: str, text: str
) -> None:
    source, forked = await _fork_written_behind_a_released_source(world)
    monkeypatch.setenv(setting, value)
    reset_all_settings()
    await hold_and_serve(source)
    (failed,) = await world.until_event(forked, "session.failed")
    assert failed.data == {"code": "fork_refused", "message": text.format(agent=world.agent)}
    (error,) = await world.until_event(source, "error")
    assert error.data == failed.data
    record = await read_record(forked)
    assert record is not None
    assert record.sandbox_session_id is None


async def test_an_input_on_the_new_session_waits_for_the_fork_and_runs_on_its_holder(world: SessionWorld) -> None:
    source = await world.opened_with_a_turn()
    await world.turn_held(source, "busy", turn=2)
    with pytest.raises(ConflictError, match=r"^a turn is running$"):
        await fork_session(source)
    world.kind.hold_turn.set()
    await world.until_event(source, "turn.ended", count=2)
    await world.idle(source)
    forked = str((await fork_session(source))["id"])
    accepted = await world.send(forked, "on the fork")
    assert accepted["turn"] is None
    await world.until_event(forked, "session.opened")
    (started,) = await world.until_event(forked, "turn.started")
    assert started.turn == 1
    await world.until_event(forked, "turn.ended")


def _fork_holders(monkeypatch: pytest.MonkeyPatch) -> list[Holder]:
    """Each holder a source's fork continues its hold into, in the order the forks took them."""
    holders: list[Holder] = []
    continue_hold = Holder.continue_hold

    def continued(source: Holder, held: HeldSession) -> Holder:
        holder = continue_hold(source, held)
        holders.append(holder)
        return holder

    monkeypatch.setattr(Holder, "continue_hold", continued)
    return holders


def _forks_served(
    monkeypatch: pytest.MonkeyPatch, then: Callable[[asyncio.Task[None]], object] | None = None
) -> asyncio.Queue[tuple[Holder, asyncio.Task[None]]]:
    """Each holder a fork serves, with its task, put once ``serve`` returned and ``then`` ran on the task."""
    served: asyncio.Queue[tuple[Holder, asyncio.Task[None]]] = asyncio.Queue()
    serve = forking_module.serve

    def serve_and_record(holder: Holder) -> None:
        serve(holder)
        task = _HOLDERS[holder.held.session_id][1]
        if then is not None:
            then(task)
        served.put_nowait((holder, task))

    monkeypatch.setattr(forking_module, "serve", serve_and_record)
    return served


async def test_a_source_hold_stopped_while_its_fork_opens_writes_nothing_more_and_its_next_holder_runs_the_fork(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await world.opened_with_a_turn()
    forks = _fork_holders(monkeypatch)
    world.kind.hold_fork.clear()
    forked = str((await fork_session(source))["id"])
    await world.until_kind_called("fork None from egress")
    holder, task = _HOLDERS[source]
    stopping = RuntimeError("listener down")
    holder.held.end_hold_on(stopping)
    held_until = await lease_until(source)
    world.kind.hold_fork.set()
    assert await hold_ended(task) is stopping
    (forked_holder,) = forks
    with pytest.raises(HoldEndedError):
        async with forked_holder.held.fenced():
            pass
    assert await lease_until(source) == held_until
    assert "session.forked" not in await world.event_names(source)
    assert not await _commands_done(source)
    assert await world.state(forked) == "opening"
    await taken_by_the_next_holder(source, forked)
    (marked,) = await world.until_event(source, "session.forked")
    assert marked.data == {"session": forked, "turn": None}
    await world.until_event(forked, "session.opened")
    assert await _commands_done(source)


async def _holder_token(session_id: str) -> str | None:
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT holder FROM sessions WHERE id = %s", (session_id,))
        (holder,) = await cursor.fetchone()
    return holder


async def test_a_fork_whose_source_stopped_during_its_fork_call_starts_no_engine_ends_no_compute_and_hands_nothing_over(
    world: SessionWorld,
) -> None:
    source = await world.opened(keep_running=True)
    world.kind.hold_fork.clear()
    forked = str((await fork_session(source))["id"])
    await world.until_kind_called("fork None from egress")
    holder, task = _HOLDERS[source]
    stopping = RuntimeError("listener down")
    holder.held.end_hold_on(stopping)
    world.kind.start_fails = ("start_failed", "engine exited")
    world.kind.hold_fork.set()
    assert await hold_ended(task) is stopping
    assert world.kind.calls[-1] == "fork None from egress"
    assert world.sandbox.destroyed == []
    assert held_here(forked) is None
    assert await _holder_token(forked) == holder.held.token
    assert await world.state(forked) == "opening"
    assert "session.failed" not in await world.event_names(forked)
    assert "session.forked" not in await world.event_names(source)
    assert not await _commands_done(source)
    world.kind.start_fails = None
    created = list(world.sandbox.created_keys)
    await taken_by_the_next_holder(source, forked)
    (marked,) = await world.until_event(source, "session.forked")
    assert marked.data == {"session": forked, "turn": None}
    await world.until_event(forked, "session.opened")
    assert world.sandbox.created_keys == created
    assert await _commands_done(source)


async def test_a_kind_s_failure_at_the_fork_s_start_whose_destroy_fails_is_one_failure_and_ends_the_forked_hold(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    source = await world.opened(keep_running=True)
    world.kind.start_fails = ("engine_auth", "x")
    world.sandbox.failing_destroys = 1
    forked = str((await fork_session(source))["id"])
    await world.until_holder_failed(caplog, forked)
    (failure,) = holder_failures(caplog, forked)
    assert isinstance(failure, SandboxError)
    assert str(failure) == DESTROY_FAILURE
    assert world.sandbox.failing_destroys == 0
    assert forked not in world.sandbox.destroyed
    forked_events = await world.events(forked)
    assert [event.data for event in forked_events if event.event == "session.failed"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert "session.opened" not in [event.event for event in forked_events]
    assert await world.state(forked) == "failed"
    source_events = await world.events(source)
    assert [event.data for event in source_events if event.event == "error"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert "session.forked" not in [event.event for event in source_events]
    assert await _commands_done(source)


async def test_a_kind_s_failure_in_its_fork_call_ends_the_fork_failed_on_both_sessions(world: SessionWorld) -> None:
    source = await world.opened()
    world.kind.fork_fails = ("engine_auth", "x")
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    assert failed.data == {"code": "engine_auth", "message": "x"}
    await world.until_destroyed(forked)
    await world.released(forked)
    assert "fork fail written" in world.kind.calls
    forked_events = await world.event_names(forked)
    assert forked_events.count("session.failed") == 1
    assert "session.opened" not in forked_events
    assert await world.state(forked) == "failed"
    source_events = await world.events(source)
    assert [event.data for event in source_events if event.event == "error"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert "session.forked" not in [event.event for event in source_events]
    assert await _commands_done(source)


async def test_a_kind_that_fails_its_fork_call_and_then_raises_ends_the_fork_once_on_both_sessions(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    source = await world.opened()
    world.kind.fork_fails = ("engine_auth", "x")
    world.kind.fork_raises_after_fail = "after its failure"
    forked = str((await fork_session(source))["id"])
    await world.until_event(forked, "session.failed")
    await world.until_destroyed(forked)
    await world.released(forked)
    forked_events = await world.events(forked)
    assert [event.data for event in forked_events if event.event == "session.failed"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert "session.opened" not in [event.event for event in forked_events]
    source_events = await world.events(source)
    assert [event.data for event in source_events if event.event == "error"] == [
        {"code": "engine_auth", "message": "x"}
    ]
    assert "session.forked" not in [event.event for event in source_events]
    assert await _commands_done(source)
    (raised,) = raised_after_failure(caplog, forked)
    assert "after its failure" in raised


async def test_a_fork_opened_session_s_hold_outlives_its_source_s_once_the_fork_is_done(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = _forks_served(monkeypatch)
    source = await world.opened(keep_running=True)
    forked = str((await fork_session(source))["id"])
    forked_holder, _ = await asyncio.wait_for(served.get(), WAIT_TIMEOUT_S)
    await world.until_event(forked, "session.opened")
    await world.until_event(source, "session.forked")
    assert held_here(forked) is forked_holder
    holder, task = _HOLDERS[source]
    stopping = RuntimeError("listener down")
    holder.held.end_hold_on(stopping)
    assert await hold_ended(task) is stopping
    await world.send(forked, "after the source stopped")
    await world.until_event(forked, "turn.ended")
    assert held_here(forked) is forked_holder


def _listener_released_after_the_fork_call(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the kind's listener past the fork's kind call; the fork's next step releases it and waits for its ``fail``
    to have been written."""
    world.kind.hold_listener.clear()
    open_reach = forking_module.open_reach

    async def open_reach_once_written(held: HeldSession) -> list[str]:
        await listener_released(world)
        return await open_reach(held)

    monkeypatch.setattr(forking_module, "open_reach", open_reach_once_written)


async def _no_failure_written(world: SessionWorld, *session_ids: str) -> None:
    for session_id in session_ids:
        assert "session.failed" not in await world.event_names(session_id)


async def _left_for_the_next_holder(world: SessionWorld, source: str, forked: str) -> None:
    """The listener's ``fail`` pending on the new session, unexecuted; the next holder of both executes it."""
    await _no_failure_written(world, source)
    world.kind.fork_fails_from_a_listener = None
    world.kind.hold_fork.set()
    await next_holder_executes_the_fail(world, forked, served=source)
    await _no_failure_written(world, source)


async def test_a_kind_s_failure_written_on_the_new_session_after_its_fork_call_is_executed_by_its_own_hold(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _listener_released_after_the_fork_call(world, monkeypatch)
    source = await world.opened()
    world.kind.fork_fails_from_a_listener = LISTENER_LOST
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    assert failed.data == LISTENER_LOST
    names = await world.event_names(forked)
    assert names.index("session.opened") < names.index("session.failed")
    await world.until_event(source, "session.forked")
    await world.until_destroyed(forked)
    await world.released(forked)
    assert world.sandbox.destroyed.count(forked) == 1
    assert forked not in world.sandbox.removed
    assert "error" not in await world.event_names(source)


async def test_a_kind_s_failure_written_on_the_new_session_where_the_fork_then_raises_is_executed_by_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _listener_released_after_the_fork_call(world, monkeypatch)
    source = await world.opened()
    gone = the_first_append_of_fails(monkeypatch, "session.opened")
    world.kind.fork_fails_from_a_listener = LISTENER_LOST
    forked = str((await fork_session(source))["id"])
    await world.until_holder_failed(caplog, source)
    assert holder_failures(caplog, source) == [gone]
    await _left_for_the_next_holder(world, source, forked)


def _the_kind_s_fail_write_fails_once(monkeypatch: pytest.MonkeyPatch, code: str) -> ConnectionError:
    """Have the first write of the kind's ``fail`` under ``code`` raise a connection reset, every other command
    writing: the failure it raises."""
    write_command = SessionWrite.write_command
    gone = ConnectionError("database connection reset")
    failed: list[str] = []

    async def failing_once(self: SessionWrite, session_id: str, kind: str, payload: dict[str, Any]) -> int:
        if kind == "fail" and payload.get("code") == code and not failed:
            failed.append(code)
            raise gone
        return await write_command(self, session_id, kind, payload)

    monkeypatch.setattr(SessionWrite, "write_command", failing_once)
    return gone


async def test_a_kind_s_failure_whose_write_fails_in_the_fork_call_ends_the_source_s_hold_on_that_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = await world.opened()
    world.kind.fork_fails_from_a_listener = LISTENER_LOST
    world.kind.listener_runs_before_the_call_returns = True
    world.kind.fork_fails = ("engine_auth", "x")
    gone = _the_kind_s_fail_write_fails_once(monkeypatch, "engine_auth")
    forked = str((await fork_session(source))["id"])
    await world.until_holder_failed(caplog, source)
    assert holder_failures(caplog, source) == [gone]
    world.kind.fork_fails = None
    await _left_for_the_next_holder(world, source, forked)


async def _a_fail_in_the_fork_call(world: SessionWorld) -> tuple[str, str]:
    """A fork whose kind wrote its failure on the new session and holds its fork call; the source's and new ids."""
    source = await world.opened()
    world.kind.fork_fails_from_a_listener = LISTENER_LOST
    world.kind.listener_runs_before_the_call_returns = True
    world.kind.hold_fork.clear()
    forked = str((await fork_session(source))["id"])
    await listener_written(world)
    return source, forked


async def test_a_kind_s_failure_written_in_the_fork_call_whose_source_stopped_is_left_for_the_next_holder(
    world: SessionWorld,
) -> None:
    source, forked = await _a_fail_in_the_fork_call(world)
    holder, task = _HOLDERS[source]
    stopping = RuntimeError("listener down")
    holder.held.end_hold_on(stopping)
    world.kind.hold_fork.set()
    assert await hold_ended(task) is stopping
    await _left_for_the_next_holder(world, source, forked)


async def test_a_kind_s_failure_written_in_the_fork_call_survives_the_stop_that_ends_the_source_s_task_past_its_bound(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    source, forked = await _a_fail_in_the_fork_call(world)
    task = _HOLDERS[source][1]
    await stop_holders()
    assert task.cancelled()
    await _left_for_the_next_holder(world, source, forked)


async def test_a_kind_s_failure_written_on_the_new_session_after_its_fork_call_survives_the_fork_s_task_ended(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reaching = asyncio.Event()
    open_reach = forking_module.open_reach
    held_reach: list[str] = []

    async def open_reach_held_once(held: HeldSession) -> list[str]:
        if not held_reach:
            held_reach.append(held.session_id)
            reaching.set()
            await asyncio.Event().wait()
        return await open_reach(held)

    monkeypatch.setattr(forking_module, "open_reach", open_reach_held_once)
    _listener_released_after_the_fork_call(world, monkeypatch)
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    source = await world.opened()
    world.kind.fork_fails_from_a_listener = LISTENER_LOST
    forked = str((await fork_session(source))["id"])
    await asyncio.wait_for(reaching.wait(), WAIT_TIMEOUT_S)
    task = _HOLDERS[source][1]
    await stop_holders()
    assert task.cancelled()
    await _left_for_the_next_holder(world, source, forked)


async def test_a_fork_s_new_hold_cancelled_in_the_step_that_served_it_ends_and_leaves_its_failure_to_its_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    forks = _fork_holders(monkeypatch)
    _listener_released_after_the_fork_call(world, monkeypatch)
    served = _forks_served(monkeypatch, then=asyncio.Task.cancel)
    source = await world.opened()
    world.kind.fork_fails_from_a_listener = LISTENER_LOST
    forked = str((await fork_session(source))["id"])
    _, task = await asyncio.wait_for(served.get(), WAIT_TIMEOUT_S)
    await world.until_event(source, "session.forked")
    await poll_until(task.done)
    assert task.cancelled()
    (forked_holder,) = forks
    assert forked_holder.held.hold.ended
    await world.until_event(forked, "session.opened")
    await next_holder_executes_the_fail(world, forked)


async def test_a_rewind_refuses_a_turn_never_run(world: SessionWorld) -> None:
    source = await world.opened_with_a_turn()
    with pytest.raises(NotFoundError, match=f"^session {source} has no turn 3$"):
        await rewind_session(source, turn=3)


async def test_an_input_committed_after_the_drain_read_its_fork_is_answered_queued_once_the_fork_begins(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await world.opened(keep_running=True)
    assert held_here(source) is not None
    read_commands = holder_module.pending_commands
    fork_read = asyncio.Event()
    read_released = asyncio.Event()

    async def read_held_once_it_holds_the_fork(session_id: str) -> list[Command]:
        commands = await read_commands(session_id)
        if not fork_read.is_set() and any(command.kind == "fork" for command in commands):
            fork_read.set()
            await park_until(read_released)
        return commands

    monkeypatch.setattr(holder_module, "pending_commands", read_held_once_it_holds_the_fork)
    world.kind.hold_fork.clear()
    await fork_session(source)
    await asyncio.wait_for(fork_read.wait(), timeout=WAIT_TIMEOUT_S)
    sending = asyncio.create_task(world.send(source, "late"))
    await world.until_event(source, "input.received")
    read_released.set()

    async def forking() -> bool:
        return any(call.startswith("fork ") for call in world.kind.calls)

    await poll_until(forking)
    accepted = await asyncio.wait_for(sending, timeout=WAIT_TIMEOUT_S)
    assert accepted["turn"] is None
    names = await world.event_names(source)
    assert "input.queued" in names
    assert "session.forked" not in names

    world.kind.hold_fork.set()
    (started,) = await world.until_event(source, "turn.started")
    assert started.data["input_id"] == accepted["input_id"]
    names = await world.event_names(source)
    assert names.index("input.queued") < names.index("session.forked") < names.index("turn.started")
