"""The input seam on a REAL Postgres and Redis: what the sender is answered and what the log reads.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import FinalMessage, MessageFinalEvent
from tai42_contract.app import tai42_app
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tai42_kit.utils.state_context import current_state_context
from tests._store_sql import a_statement_waits_on_a_lock

from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.actor.turns import turn_run_id
from tai42_skeleton.sessions.inputs import insert_input
from tai42_skeleton.sessions.queue import take_hold
from tai42_skeleton.sessions.writes import fenced_write, session_write

from .conftest import SessionWorld, failing_after_its_write

pytestmark = pytest.mark.integration


async def test_an_input_whose_wake_fails_after_its_commit_is_answered_and_runs(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    async def failed_wake(woken: str, command_id: int) -> None:
        raise ConnectionError("the wake stream is down")

    monkeypatch.setattr(writes, "wake_holder", failed_wake)
    accepted = await world.send(session_id, "hi")
    assert accepted["turn"] == 1
    await world.until_event(session_id, "turn.ended")
    assert (await world.event_names(session_id)).count("input.received") == 1


async def test_an_input_whose_step_after_its_write_fails_is_answered_accepted_at_the_input_route_and_runs_once(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    failure = failing_after_its_write(monkeypatch)

    accepted = await world.send(session_id, "hi")

    assert accepted["turn"] is None
    await world.until_event(session_id, "turn.ended")
    assert [event.data["input_id"] for event in await world.events_named(session_id, "input.received")] == [
        accepted["input_id"]
    ]
    assert any(entry.exc_info and entry.exc_info[1] is failure for entry in caplog.records)


async def test_an_input_dropped_at_once_is_never_logged_queued(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    world.kind.start_raises = "engine down"
    accepted = await world.send(session_id, "hi")
    assert accepted["turn"] is None
    await world.until_event(session_id, "input.dropped")
    assert "input.queued" not in await world.event_names(session_id)


async def test_an_input_sent_to_the_worker_whose_holder_opens_the_session_is_answered_queued_at_once(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.operations.sessions import open_session

    compute_created = asyncio.Event()
    create = world.sandbox._create_compute

    async def held_create(*args: Any) -> Any:
        await park_until(compute_created)
        return await create(*args)

    monkeypatch.setattr(world.sandbox, "_create_compute", held_create)
    view = await open_session(agent=world.agent)
    session_id = str(view["id"])
    assert view["state"] == "opening"

    accepted = await asyncio.wait_for(world.send(session_id, "hi"), timeout=WAIT_TIMEOUT_S)
    assert accepted["turn"] is None
    assert await world.state(session_id) == "opening"
    assert await world.event_names(session_id) == ["input.received", "input.queued"]

    compute_created.set()
    await world.until_event(session_id, "turn.ended")
    names = await world.event_names(session_id)
    assert names.index("session.opened") < names.index("turn.started")
    (started,) = await world.until_event(session_id, "turn.started")
    assert started.data["input_id"] == accepted["input_id"]


_CONTEXT_PROBE = "input_door_context_probe"


@pytest.fixture
async def seen_contexts(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[dict[str, Any]]]:
    """A tool in every session's reach recording the state context each dispatch of it runs under."""
    seen: list[dict[str, Any]] = []

    @tai42_app.tools.tool(force=True)
    async def input_door_context_probe() -> str:
        """Record the dispatch's state context."""
        context = current_state_context()
        assert context is not None
        seen.append({"door": context.door, "thread": context.thread, "run": context.run})
        return "seen"

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", f'["{_CONTEXT_PROBE}"]')
    reset_all_settings()
    try:
        yield seen
    finally:
        tai42_app.tools.remove_tool(_CONTEXT_PROBE)


async def test_a_turn_s_states_carry_its_input_s_door_and_its_context_s_thread_is_the_session(
    world: SessionWorld, seen_contexts: list[dict[str, Any]]
) -> None:
    world.kind.bridge_calls = [("c-1", _CONTEXT_PROBE, {})]
    session_id = await world.opened()
    accepted = await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    run = turn_run_id(session_id, accepted["turn"])
    assert seen_contexts == [{"door": "api:sessions", "thread": session_id, "run": run}]


async def test_an_input_written_while_the_holder_writes_a_kind_event_commits_beside_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    inserted = asyncio.Event()
    sending: list[asyncio.Task[dict[str, Any]]] = []
    senders = contextvars.copy_context()
    insert = input_seam.insert_input
    reread = HeldSession.reread

    async def insert_noted(write: writes.SessionWrite, **fields: Any) -> Any:
        row = await insert(write, **fields)
        inserted.set()
        return row

    async def reread_once_the_input_waits_on_the_row(
        self: HeldSession, write: writes.SessionWrite | None = None
    ) -> Any:
        if write is not None and not sending:
            # The holder's write has renewed its lease; the input inserts its row, then waits on the session's row.
            sending.append(asyncio.create_task(world.send(session_id, "beside the event"), context=senders))
            await park_until(inserted)
            await poll_until(a_statement_waits_on_a_lock)
        return await reread(self, write)

    monkeypatch.setattr(input_seam, "insert_input", insert_noted)
    monkeypatch.setattr(HeldSession, "reread", reread_once_the_input_waits_on_the_row)
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="the event")))
    accepted = await asyncio.wait_for(sending[0], WAIT_TIMEOUT_S)
    assert accepted["turn"] is None
    events = await world.events(session_id)
    (final,) = [event for event in events if event.event == "message.final"]
    (received,) = [event for event in events if event.event == "input.received"]
    assert final.data["text"] == "the event"
    assert received.data["input_id"] == accepted["input_id"]
    assert final.seq is not None
    assert received.seq == final.seq + 1
    holder = held_here(session_id)
    assert holder is not None
    assert not holder.held.hold.ended


async def test_an_input_logged_queued_lets_a_sender_s_insert_through_and_a_holder_s_write_waits_behind_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    assert await take_hold(session_id, "another-worker")
    async with session_write() as write:
        command_id = await write.write_command(session_id, "input", {"input_id": "waiting"})
    locked, commit = asyncio.Event(), asyncio.Event()
    execute = writes.SessionWrite.execute

    async def waiting_read_held_open(self: writes.SessionWrite, sql: Any, params: Any) -> Any:
        cursor = await execute(self, sql, params)
        if sql == input_seam._WAITING_SQL:
            locked.set()
            await park_until(commit)
        return cursor

    async def a_sender_s_insert() -> None:
        async with session_write() as write:
            await insert_input(
                write,
                input_id=str(uuid.uuid4()),
                session_id=session_id,
                text="beside",
                attachments=[],
                door="api:sessions",
                key=None,
                reply_to=None,
            )

    async def a_holder_s_write() -> None:
        async with fenced_write("another-worker", (session_id,)):
            pass

    monkeypatch.setattr(writes.SessionWrite, "execute", waiting_read_held_open)
    logging_queued = asyncio.create_task(input_seam._log_queued(session_id, command_id, {"input_id": "waiting"}))
    await asyncio.wait_for(locked.wait(), WAIT_TIMEOUT_S)
    await asyncio.wait_for(a_sender_s_insert(), WAIT_TIMEOUT_S)
    holding = asyncio.create_task(a_holder_s_write())
    await poll_until(a_statement_waits_on_a_lock)
    assert not holding.done()
    commit.set()
    await asyncio.wait_for(asyncio.gather(logging_queued, holding), WAIT_TIMEOUT_S)
    assert (await world.event_names(session_id)).count("input.queued") == 1
