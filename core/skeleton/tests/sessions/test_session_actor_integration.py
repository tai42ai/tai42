"""The session and its actor on a REAL Postgres and Redis: the open, a turn, the stop, the close and the expiry.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.sessions import (
    close_session,
    delete_agent,
    get_session,
    list_sessions,
    open_session,
    rewind_session,
    stop_session,
)
from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import started_turns
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.store import sessions_transaction
from tai42_skeleton.sessions.streams import wake_holder

from .conftest import DESTROY_FAILURE, SessionWorld

pytestmark = pytest.mark.integration


async def test_an_open_creates_builds_and_opens_on_the_holder(world: SessionWorld) -> None:
    session_id = await world.opened()
    assert await world.state(session_id) == "idle"
    assert world.sandbox.created_keys == [session_id]
    assert world.kind.calls[0] == "build 1 after None"
    detail = await get_session(session_id)
    assert detail["compute"] == "running"
    assert detail["usage"] == {"turns": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
    listing = await list_sessions()
    assert session_id in [item["id"] for item in listing["items"]]


async def test_an_input_runs_one_turn_and_its_row_carries_the_kind_usage(world: SessionWorld) -> None:
    session_id = await world.opened()
    accepted = await world.send(session_id, "hi")
    assert accepted["turn"] == 1
    await world.until_event(session_id, "turn.ended")
    names = [event.event for event in await world.events(session_id)]
    assert names[names.index("turn.started") :] == ["turn.started", "message.final", "usage", "turn.ended"]
    assert "message.delta" not in names
    detail = await get_session(session_id)
    assert detail["usage"] == {"turns": 1, "input_tokens": 3, "output_tokens": 5, "cost_usd": 0.25}
    assert detail["state"] == "idle"
    assert "place" in world.kind.calls
    assert "start" in world.kind.calls


async def test_an_input_while_a_turn_runs_queues_and_runs_after_it(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.hold_turn.clear()
    first = await world.send(session_id, "one")
    second = await world.send(session_id, "two")
    assert (first["turn"], second["turn"]) == (1, None)
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended", count=2)
    started = [event for event in await world.events(session_id) if event.event == "turn.started"]
    assert [event.turn for event in started] == [1, 2]
    assert [event.event for event in await world.events(session_id)].count("input.queued") == 1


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
    assert (session_id, True) in world.sandbox.destroyed
    with pytest.raises(ConflictError, match=f"session {session_id} is closed"):
        await world.send(session_id, "late")


async def test_a_template_with_open_sessions_is_not_deleted(world: SessionWorld) -> None:
    await world.opened()
    with pytest.raises(ConflictError, match=f"agent {world.agent} has 1 open sessions"):
        await delete_agent(world.agent)


async def test_a_session_past_its_deadline_reads_expired_and_refuses_an_input(world: SessionWorld) -> None:
    session_id = await world.opened()
    async with sessions_transaction() as conn:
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


async def test_an_input_whose_turn_ran_before_its_wake_was_published_answers_its_turn_and_never_reads_queued(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    wake_released = asyncio.Event()

    async def held_wake(woken: str, command_id: int) -> None:
        assert await hold_and_serve(woken) is not None
        await wake_released.wait()
        await wake_holder(woken, command_id)

    monkeypatch.setattr(writes, "wake_holder", held_wake)
    sent = asyncio.create_task(world.send(session_id, "hi"))
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    wake_released.set()
    accepted = await asyncio.wait_for(sent, timeout=10)
    assert accepted["turn"] == 1
    names = [event.event for event in await world.events(session_id)]
    assert "input.queued" not in names


async def test_an_input_whose_wake_fails_raises_and_leaves_no_answer_expected(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    async def failed_wake(woken: str, command_id: int) -> None:
        raise ConnectionError("the wake stream is down")

    monkeypatch.setattr(writes, "wake_holder", failed_wake)
    with pytest.raises(ConnectionError, match=r"^the wake stream is down$"):
        await world.send(session_id, "hi")
    assert started_turns._EXPECTED == {}


async def test_the_holder_releases_when_the_queue_is_empty(world: SessionWorld) -> None:
    session_id = await world.opened()

    await world.released(session_id)


class _Reader:
    """A reader that leaves after its first live read."""

    def __init__(self) -> None:
        self.reads = 0

    async def is_disconnected(self) -> bool:
        self.reads += 1
        return self.reads > 1


async def _attached(session_id: str, after: int = 0) -> list[dict]:
    from tai42_skeleton.sessions.attach import attach_frames
    from tai42_skeleton.sessions.store import read_record

    record = await read_record(session_id)
    assert record is not None
    frames = [frame async for frame in attach_frames(_Reader(), record, after)]  # type: ignore[arg-type]
    return [json.loads(frame.split("data: ", 1)[1]) for frame in frames if "data: " in frame]


async def test_an_attach_replays_the_log_then_reads_the_live_stream(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    frames = await _attached(session_id)
    names = [frame["event"] for frame in frames]
    assert names[0] == "session.opened"
    assert names.index("turn.started") < names.index("message.final") < names.index("turn.ended")
    seqs = [frame["seq"] for frame in frames]
    assert seqs == sorted(seqs)
    later = await _attached(session_id, after=seqs[2])
    assert [frame["seq"] for frame in later] == seqs[3:]


async def test_a_closed_session_s_attach_replays_and_ends(world: SessionWorld) -> None:
    session_id = await world.opened()
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    frames = await _attached(session_id)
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


async def _past(session_id: str, column: str) -> None:
    sql = {
        "expires_at": "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
        "removal_at": "UPDATE sessions SET removal_at = now() - interval '1 second' WHERE id = %s",
        "idle": "UPDATE sessions SET last_turn_at = now() - interval '1 day', opened_at = now() - interval '1 day' "
        "WHERE id = %s",
    }[column]
    async with sessions_transaction() as conn:
        await conn.execute(sql, (session_id,))


async def test_the_walk_expires_a_session_past_its_deadline_then_removes_it(world: SessionWorld) -> None:
    from tai42_skeleton.sessions.reaper import walk_session
    from tai42_skeleton.sessions.store import read_record

    session_id = await world.opened()
    await world.released(session_id)
    await _past(session_id, "expires_at")
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))
    (expired,) = await world.until_event(session_id, "session.expired")
    assert expired.data["cause"] == "lifetime"
    assert await world.state(session_id) == "expired"
    assert "shutdown" in world.kind.calls
    await world.released(session_id)
    await _past(session_id, "removal_at")
    await _past(session_id, "idle")
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))

    async def removed() -> bool:
        return await read_record(session_id) is None

    await world.until(removed)
    assert world.kind.removed == [session_id]


async def test_the_walk_sleeps_an_idle_session_and_an_input_wakes_it(world: SessionWorld) -> None:
    from tai42_skeleton.sessions.reaper import walk_session
    from tai42_skeleton.sessions.store import read_record

    session_id = await world.opened()
    await world.released(session_id)
    await _past(session_id, "idle")
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))
    await world.until_event(session_id, "session.asleep")
    assert (await get_session(session_id))["compute"] == "asleep"
    await world.released(session_id)
    await world.send(session_id, "again")
    await world.until_event(session_id, "session.woke")
    await world.until_event(session_id, "turn.ended")


async def test_a_version_move_rebuilds_on_the_new_version(world: SessionWorld) -> None:
    from tai42_contract.sessions import AgentTemplateBody

    from tai42_skeleton.operations.sessions import move_session_version
    from tai42_skeleton.operations.sessions.template_store import agent_template_store

    session_id = await world.opened()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    await world.idle(session_id)
    await move_session_version(session_id)
    (moved,) = await world.until_event(session_id, "session.agent_version")
    assert moved.data == {"from": 1, "to": 2}
    assert "build 2 after 1" in world.kind.calls


async def test_a_failing_build_fails_the_open_under_its_code(world: SessionWorld) -> None:
    world.kind.build_raises = "no disk"
    view = await open_session(agent=world.agent)
    (failed,) = await world.until_event(view["id"], "session.failed")
    assert failed.data == {"code": "open_failed", "message": "no disk"}
    assert await world.state(view["id"]) == "failed"


async def test_a_failing_start_drops_the_input_and_fails_the_session(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.start_raises = "engine down"
    await world.send(session_id, "hi")
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {"code": "start_failed", "message": "engine down"}
    (dropped,) = await world.until_event(session_id, "input.dropped")
    assert dropped.data["cause"] == "failed"
    assert "turn.started" not in [event.event for event in await world.events(session_id)]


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
    from tai42_kit.settings import reset_all_settings

    from tai42_skeleton.channels.notifications_sink import read_notifications
    from tai42_skeleton.sessions.reaper import walk_session
    from tai42_skeleton.sessions.store import read_record

    async def walk() -> None:
        record = await read_record(session_id)
        assert record is not None
        await walk_session(record, datetime.now(UTC))

    world.kind.shutdown_failure = "the engine did not stop"
    session_id = await world.opened()
    await world.released(session_id)
    await _past(session_id, "expires_at")
    # The feed's Redis refuses the connection: the notification's write fails on the real write path.
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://127.0.0.1:1/0")
    reset_all_settings()
    await walk()
    (refused,) = await world.until_event(session_id, "error")
    assert (refused.turn, refused.data["code"]) == (0, "expire_failed")
    await world.released(session_id)
    names = [event.event for event in await world.events(session_id)]
    assert "kind.shutdown_failed" not in names
    assert "session.expired" not in names

    monkeypatch.setenv("INTERACTIONS_REDIS_URL", os.environ["TAI42_SKELETON_REAL_REDIS_URL"])
    reset_all_settings()
    await walk()
    await world.until_event(session_id, "session.expired")
    names = [event.event for event in await world.events(session_id)]
    assert names.count("kind.shutdown_failed") == 1
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    assert names.count("error") == 1
    record = await read_record(session_id)
    assert record is not None
    feed = await read_notifications(record.owner, deployment_wide=False)
    (notice,) = [stored for stored in feed if session_id in stored["message"]]
    assert notice["message"].startswith(f"Your session {session_id} ({record.agent}) has ended;")


async def test_an_expire_whose_holder_was_lost_after_the_sleep_is_ended_by_the_next_walk_with_no_shutdown(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_kit.settings import reset_all_settings

    from tai42_skeleton.channels.notifications_sink import read_notifications
    from tai42_skeleton.sessions.actor.compute import compute_state
    from tai42_skeleton.sessions.actor.workers import stop_holders
    from tai42_skeleton.sessions.reaper import walk_session
    from tai42_skeleton.sessions.store import read_record

    async def walk() -> None:
        record = await read_record(session_id)
        assert record is not None
        await walk_session(record, datetime.now(UTC))

    slept = world.sandbox.sleep_session
    asleep = asyncio.Event()

    async def sleep_then_wait_to_be_lost(sandbox_session_id: str) -> None:
        await slept(sandbox_session_id)
        if not asleep.is_set():
            asleep.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(world.sandbox, "sleep_session", sleep_then_wait_to_be_lost)
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", os.environ["TAI42_SKELETON_REAL_REDIS_URL"])
    reset_all_settings()
    world.kind.shutdown_failure = "the engine did not stop"
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await _past(session_id, "expires_at")
    await walk()
    await asyncio.wait_for(asleep.wait(), timeout=10)
    # The holder is lost once the kit's sleep returned, before its write: its task ended, its lease lapsed.
    await stop_holders()
    async with sessions_transaction() as conn:
        await conn.execute("UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = %s", (session_id,))
    record = await read_record(session_id)
    assert record is not None
    names = [event.event for event in await world.events(session_id)]
    assert (names.count("kind.shutdown_failed"), "session.expired" in names) == (1, False)
    assert await compute_state(record.sandbox_session_id) == "asleep"
    assert world.kind.calls.count("shutdown") == shutdowns + 1

    await walk()
    await world.until_event(session_id, "session.expired")
    names = [event.event for event in await world.events(session_id)]
    assert (names.count("kind.shutdown_failed"), names.count("session.expired")) == (1, 1)
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    assert world.kind.calls.count("shutdown") == shutdowns + 1
    record = await read_record(session_id)
    assert record is not None
    assert record.state == "expired"
    assert await compute_state(record.sandbox_session_id) == "asleep"
    feed = await read_notifications(record.owner, deployment_wide=False)
    (notice,) = [stored for stored in feed if session_id in stored["message"]]
    assert notice["message"].startswith(f"Your session {session_id} ({record.agent}) has ended;")


async def test_a_close_whose_destroy_failed_is_left_to_the_next_walk_and_never_run_again_on_its_hold(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_kit.settings import reset_all_settings

    from tai42_skeleton.sessions.reaper import walk_session
    from tai42_skeleton.sessions.store import read_record

    monkeypatch.setenv("INTERACTIONS_REDIS_URL", os.environ["TAI42_SKELETON_REAL_REDIS_URL"])
    reset_all_settings()
    world.kind.shutdown_failure = "the engine did not stop"
    world.sandbox.failing_destroys = 1_000
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await close_session(session_id)
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "close_failed", "message": DESTROY_FAILURE}
    await world.released(session_id)
    names = [event.event for event in await world.events(session_id)]
    assert (names.count("kind.shutdown_failed"), names.count("error"), "session.closed" in names) == (1, 1, False)
    assert world.kind.calls.count("shutdown") == shutdowns + 1
    assert await world.state(session_id) == "closing"

    # The next walk's holder runs the taken close again: the compute still up at the ledger, the shutdown called again.
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))
    await world.until_event(session_id, "error", count=2)
    await world.released(session_id)
    names = [event.event for event in await world.events(session_id)]
    assert (names.count("kind.shutdown_failed"), names.count("error")) == (1, 2)
    assert world.kind.calls.count("shutdown") == shutdowns + 2


async def test_a_close_whose_destroy_failed_after_the_compute_went_down_is_completed_by_the_walk_with_no_shutdown(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_kit.settings import reset_all_settings

    from tai42_skeleton.channels.notifications_sink import read_notifications
    from tai42_skeleton.sessions.reaper import walk_session
    from tai42_skeleton.sessions.store import read_record

    monkeypatch.setenv("INTERACTIONS_REDIS_URL", os.environ["TAI42_SKELETON_REAL_REDIS_URL"])
    reset_all_settings()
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
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))
    await world.until_event(session_id, "session.closed")
    await world.released(session_id)

    assert world.kind.calls.count("shutdown") == shutdowns + 1
    names = [event.event for event in await world.events(session_id)]
    assert (names.count("kind.shutdown_failed"), names.count("error"), names.count("session.closed")) == (1, 1, 1)
    assert names.index("kind.shutdown_failed") < names.index("error") < names.index("session.closed")
    assert await world.state(session_id) == "closed"
    assert session_id not in world.sandbox.disks
    feed = await read_notifications(record.owner, deployment_wide=False)
    (notice,) = [stored for stored in feed if session_id in stored["message"]]
    assert notice["message"].startswith(f"Your session {session_id} ({record.agent}) was closed;")


async def test_a_command_written_as_the_holder_releases_is_executed_by_that_holder_without_the_walk(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_skeleton.sessions.actor import holder as holder_module
    from tai42_skeleton.sessions.queue import pending_commands

    session_id = await world.opened()
    await world.released(session_id)
    release_hold = holder_module.release_hold
    sending: list[asyncio.Task[dict]] = []
    # The sender acts as the test's identity, never the holder's own context.
    senders = contextvars.copy_context()

    async def a_send_before_the_release(released_id: str, token: str) -> bool:
        if not sending:
            # An input is written between the holder's read of an empty queue and its release statement.
            sending.append(asyncio.create_task(world.send(released_id, "as it released"), context=senders))

            async def written() -> bool:
                return any(command.kind == "input" for command in await pending_commands(released_id))

            await world.until(written)
        return await release_hold(released_id, token)

    monkeypatch.setattr(holder_module, "release_hold", a_send_before_the_release)
    await world.send(session_id, "first")
    await world.until_event(session_id, "turn.ended", count=2)
    assert sending
    await sending[0]
    events = await world.events(session_id)
    texts = [event.data["text"] for event in events if event.event == "message.final"]
    assert texts == ["echo: first", "echo: as it released"]
    await world.released(session_id)
