"""The fork on a REAL Postgres and Redis: the new session opened by the source's holder, every end one write on both.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import pytest
from tai42_contract.sessions import ForkedFrom

from tai42_skeleton.operations.errors import ConflictError, NotFoundError
from tai42_skeleton.operations.limits import effective_limits
from tai42_skeleton.operations.sessions import close_session, fork_session, rewind_session
from tai42_skeleton.operations.sessions.pinned_template import template_at
from tai42_skeleton.operations.sessions.session_holds import try_hold
from tai42_skeleton.operations.sessions.session_open import insert_counted
from tai42_skeleton.operations.sessions.session_views import caller
from tai42_skeleton.sessions.store import read_record, sessions_transaction

from .conftest import SessionWorld

pytestmark = pytest.mark.integration


async def _with_a_turn(world: SessionWorld) -> str:
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    return session_id


async def _commands_done(session_id: str) -> bool:
    async with sessions_transaction() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM session_commands WHERE session_id = %s AND kind = 'fork' AND done_at IS NULL",
            (session_id,),
        )
        (pending,) = await cursor.fetchone()
    return int(pending) == 0


async def test_a_fork_opens_the_new_session_with_the_workspace_and_ends_in_one_write(world: SessionWorld) -> None:
    source = await _with_a_turn(world)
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
    assert "build 1 after 1" in world.kind.calls
    assert await _commands_done(source)
    record = await read_record(forked)
    assert record is not None
    assert record.agent_version == 1
    assert record.forked_from == ForkedFrom(session=source, turn=None)


async def test_a_fork_names_a_turn_the_conversation_holds(world: SessionWorld) -> None:
    source = await _with_a_turn(world)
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
    source = await _with_a_turn(world)
    world.kind.fork_raises = "no engine state"
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    (error,) = await world.until_event(source, "error")
    assert failed.data == {"code": "fork_failed", "message": "no engine state"}
    assert error.data == failed.data
    assert await world.state(forked) == "failed"
    names = [event.event for event in await world.events(source)]
    assert "session.forked" not in names
    assert "session.opened" not in [event.event for event in await world.events(forked)]
    assert await _commands_done(source)


async def test_a_keep_running_fork_whose_start_raises_fails_both_logs_under_start_failed(world: SessionWorld) -> None:
    source = await world.opened(keep_running=True)
    world.kind.start_raises = "engine down"
    forked = str((await fork_session(source))["id"])
    (failed,) = await world.until_event(forked, "session.failed")
    assert failed.data == {"code": "start_failed", "message": "engine down"}
    (error,) = await world.until_event(source, "error")
    assert error.data == failed.data


async def test_a_fork_whose_turn_a_rewind_ahead_dropped_is_refused_on_both_logs(world: SessionWorld) -> None:
    source = await _with_a_turn(world)
    await world.send(source, "again")
    await world.until_event(source, "turn.ended", count=2)
    await world.idle(source)
    await world.released(source)
    template = await template_at(world.agent, 1)
    async with sessions_transaction() as conn:
        await conn.execute(
            "INSERT INTO session_commands (session_id, kind, payload) VALUES (%s, 'rewind', '{\"turn\": 1}')",
            (source,),
        )
    forked = await insert_counted(
        limits=await effective_limits(caller()),
        template=template,
        keep_running=False,
        network="egress",
        state_lifetime=None,
        forked_from=ForkedFrom(session=source, turn=2),
    )
    await try_hold(source)
    (failed,) = await world.until_event(forked, "session.failed")
    text = "turn 2 is not in the conversation: dropped by the rewind to 1"
    assert failed.data == {"code": "fork_refused", "message": text}
    (error,) = await world.until_event(source, "error")
    assert error.data == failed.data
    assert world.sandbox.workspace_files(forked) == {}


async def test_an_input_on_the_new_session_waits_for_the_fork_and_runs_on_its_holder(world: SessionWorld) -> None:
    source = await _with_a_turn(world)
    world.kind.hold_turn.clear()
    await world.send(source, "busy")
    await world.until_event(source, "turn.started", count=2)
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


async def test_a_rewind_refuses_a_turn_never_run(world: SessionWorld) -> None:
    source = await _with_a_turn(world)
    with pytest.raises(NotFoundError, match=f"^session {source} has no turn 3$"):
        await rewind_session(source, turn=3)
