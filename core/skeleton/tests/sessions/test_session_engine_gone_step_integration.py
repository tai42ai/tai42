"""The kind's report of its engine's end during the step that serves a turn, on a REAL Postgres and Redis.

The step ends at the report: the input is dropped ``engine gone`` in the report's write, beside the loss and the
session's one ``error``, its sender answered once and no ``turn.started``; an engine turn's command is left unapplied
there. A later raise of the step's call writes its ``session.failed`` alone, as does an owner the step cannot bind. A
report that waits on the ``turn.started`` write is the turn's.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.agent_kinds import RuntimeRefused, SessionRuntime
from tai42_contract.sessions import SessionInput
from tai42_kit.time_testing import poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import engine_turns, turns
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.log import LoggedEvent

from .conftest import (
    ENGINE_ORIGIN,
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    commands_taken_and_done,
    until_commands_done,
)

pytestmark = pytest.mark.integration

#: What the kind reports as its engine's end in these tests.
GONE = "process exited"

_REPLY_TO = {"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"}


async def _delivered(session_id: str, text: str) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text=text), reply_to=_REPLY_TO)


def _reporting_in_place_credentials(world: SessionWorld, *, raises: str | None = None) -> None:
    """Have ``kind.place_credentials`` report its engine's end, then raise ``raises`` where given."""

    async def place(rt: SessionRuntime) -> None:
        world.kind.calls.append("place")
        await rt.engine_gone(GONE)
        if raises is not None:
            raise RuntimeError(raises)

    world.kind.place_credentials = place  # type: ignore[method-assign]


def _shown(event: LoggedEvent) -> tuple[str, int, dict[str, Any]]:
    """The event's name, turn and data, an ``input.dropped``'s data its input and its cause."""
    if event.event == "input.dropped":
        return event.event, event.turn, {"input_id": event.data["input_id"], "cause": event.data["cause"]}
    return event.event, event.turn, event.data


def _the_write_of(events: list[LoggedEvent], name: str) -> list[tuple[str, int, dict[str, Any]]]:
    """The events of the write that logged the first ``name``: those logged at that write's transaction time."""
    at = next(event.at for event in events if event.event == name)
    return [_shown(event) for event in events if event.at == at]


def _calls_since(world: SessionWorld, mark: int, call: str) -> int:
    return world.kind.calls[mark:].count(call)


async def _until_called_since(world: SessionWorld, mark: int, call: str) -> None:
    """Wait for the kind to have been called with ``call`` since its ``mark``-th call."""

    async def called() -> bool:
        return _calls_since(world, mark, call) > 0

    await poll_until(called)


async def test_a_report_inside_place_credentials_drops_the_input_engine_gone_in_the_report_s_write(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    _reporting_in_place_credentials(world)
    mark = len(world.kind.calls)

    sent = await _delivered(session_id, "hello")

    assert sent["turn"] is None
    await until_commands_done(world, session_id, "input")
    await _until_called_since(world, mark, "start")
    events = await world.events(session_id)
    assert _the_write_of(events, "input.dropped") == [
        ("error", 0, {"code": "engine_gone", "message": GONE}),
        ("input.dropped", 0, {"input_id": sent["input_id"], "cause": "engine gone"}),
    ]
    assert "turn.started" not in [event.event for event in events]
    assert len(replies.sent) == 1
    (line,) = replies.sent
    assert line == SessionReply(
        reply_id=f"session-{session_id}-input-{sent['input_id']}",
        route_name="line",
        address="alice",
        text=None,
        inbound_kind="message",
        line="unavailable",
        turn_message_id="m-1",
    )
    await world.idle(session_id)
    assert _calls_since(world, mark, "place") == 1
    assert _calls_since(world, mark, "start") == 1
    assert "session.failed" not in await world.event_names(session_id)


async def test_a_report_after_the_step_s_last_call_and_before_turn_started_drops_the_input_with_the_loss(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "first")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    world.kind.start_work = None
    compute = turns.compute_tool_reach

    async def reported_then_computed(*args: Any) -> Any:
        await world.runtime.engine_gone(GONE)
        return await compute(*args)

    monkeypatch.setattr(turns, "compute_tool_reach", reported_then_computed)
    mark = len(world.kind.calls)

    sent = await world.send(session_id, "second")

    assert sent["turn"] is None
    await until_commands_done(world, session_id, "input", count=2)
    await _until_called_since(world, mark, "shutdown")
    events = await world.events(session_id)
    assert _the_write_of(events, "input.dropped") == [
        ("background.lost", 1, {"work_id": "w1", "cause": "engine gone"}),
        ("error", 0, {"code": "engine_gone", "message": GONE}),
        ("input.dropped", 0, {"input_id": sent["input_id"], "cause": "engine gone"}),
    ]
    assert [event.event for event in events].count("turn.started") == 1
    assert _calls_since(world, mark, "place") == 1
    assert not [call for call in world.kind.calls[mark:] if call.startswith("turn ")]
    await world.released(session_id)
    assert await world.state(session_id) == "idle"


async def test_a_report_then_a_raise_of_place_credentials_drops_the_input_once_and_fails_the_session_alone(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    _reporting_in_place_credentials(world, raises="placement broke")

    sent = await world.send(session_id, "hello")

    assert sent["turn"] is None
    await world.until_event(session_id, "session.failed")
    await world.released(session_id)
    events = await world.events(session_id)
    assert [event.data["cause"] for event in events if event.event == "input.dropped"] == ["engine gone"]
    assert _the_write_of(events, "session.failed") == [
        ("session.failed", 0, {"code": "placement_failed", "message": "placement broke"}),
    ]
    assert "turn.started" not in [event.event for event in events]
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    assert await world.state(session_id) == "failed"


async def test_a_report_inside_an_engine_turn_s_step_leaves_its_command_unapplied_in_the_report_s_write(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    _reporting_in_place_credentials(world)
    mark = len(world.kind.calls)

    with pytest.raises(RuntimeRefused, match=r"^engine ended before the turn opened$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")

    await _until_called_since(world, mark, "start")
    events = await world.events(session_id)
    assert _the_write_of(events, "error") == [
        ("error", 0, {"code": "engine_gone", "message": GONE}),
        ("error", 0, {"code": "engine_turn_refused", "message": "engine ended before the turn opened"}),
    ]
    assert "turn.started" not in [event.event for event in events]
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, True)]
    assert _calls_since(world, mark, "place") == 1
    assert _calls_since(world, mark, "start") == 1
    assert await world.state(session_id) == "idle"


async def test_a_report_while_the_engine_turn_s_step_reads_the_compute_leaves_its_command_unapplied(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    compute = engine_turns.compute_state

    async def reported_then_read(*args: Any) -> Any:
        await world.runtime.engine_gone(GONE)
        return await compute(*args)

    monkeypatch.setattr(engine_turns, "compute_state", reported_then_read)
    mark = len(world.kind.calls)

    with pytest.raises(RuntimeRefused, match=r"^engine ended before the turn opened$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")

    events = await world.events(session_id)
    assert _the_write_of(events, "error") == [
        ("error", 0, {"code": "engine_gone", "message": GONE}),
        ("error", 0, {"code": "engine_turn_refused", "message": "engine ended before the turn opened"}),
    ]
    assert "turn.started" not in [event.event for event in events]
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, True)]
    assert _calls_since(world, mark, "place") == 0


async def test_a_report_while_the_input_s_step_binds_its_identity_drops_it_in_the_report_s_write(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    rebuild = turns.rebuild_door_identity
    reports: list[str] = []

    async def reported_then_rebuilt(principal: str, *, door: str) -> Any:
        if not reports:
            reports.append(GONE)
            await world.runtime.engine_gone(GONE)
        return await rebuild(principal, door=door)

    monkeypatch.setattr(turns, "rebuild_door_identity", reported_then_rebuilt)
    mark = len(world.kind.calls)

    sent = await world.send(session_id, "hello")

    assert sent["turn"] is None
    await until_commands_done(world, session_id, "input")
    await _until_called_since(world, mark, "start")
    events = await world.events(session_id)
    assert _the_write_of(events, "input.dropped") == [
        ("error", 0, {"code": "engine_gone", "message": GONE}),
        ("input.dropped", 0, {"input_id": sent["input_id"], "cause": "engine gone"}),
    ]
    assert "turn.started" not in [event.event for event in events]
    assert _calls_since(world, mark, "start") == 1
    assert _calls_since(world, mark, "place") == 0


async def test_a_report_waiting_on_the_turn_started_write_is_the_turn_s(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    keep = turns.keep_tool_reach
    reports: list[asyncio.Task[None]] = []

    async def kept_with_a_report_waiting(*args: Any) -> None:
        reports.append(asyncio.create_task(world.runtime.engine_gone(GONE)))
        await asyncio.sleep(0)
        await keep(*args)

    monkeypatch.setattr(turns, "keep_tool_reach", kept_with_a_report_waiting)

    await world.send(session_id, "hello")

    (ended,) = await world.until_event(session_id, "turn.ended")
    await reports[0]
    assert {key: ended.data[key] for key in ("stopped", "cause")} == {"stopped": True, "cause": "engine gone"}
    events = await world.events(session_id)
    assert [event.event for event in events if event.event in {"error", "input.dropped"}] == ["error"]
    assert _the_write_of(events, "error")[-1] == ("error", 0, {"code": "engine_gone", "message": GONE})
    assert [event.data for event in events if event.event == "error"] == [{"code": "engine_gone", "message": GONE}]


def _owner_unbound_after_a_report(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the input's step report its engine's end while it binds the owner, whose bind then refuses."""

    async def reported_then_unbound(principal: str, *, door: str) -> Any:
        await world.runtime.engine_gone(GONE)
        raise IdentityBindError(door=door, cause="its principal is disabled")

    monkeypatch.setattr(turns, "rebuild_door_identity", reported_then_unbound)


def _dropped_and_failed(events: list[LoggedEvent]) -> list[tuple[str, Any, Any]]:
    return [
        (event.event, event.data.get("code"), event.data.get("cause"))
        for event in events
        if event.event in {"error", "input.dropped", "session.failed"}
    ]


async def test_a_report_while_an_unbindable_owner_is_bound_drops_the_input_and_fails_the_session_input_failed(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    _owner_unbound_after_a_report(world, monkeypatch)

    sent = await world.send(session_id, "hello")

    assert sent["turn"] is None
    await world.until_event(session_id, "session.failed")
    await until_commands_done(world, session_id, "input")
    events = await world.events(session_id)
    assert _dropped_and_failed(events) == [
        ("error", "engine_gone", None),
        ("input.dropped", None, "engine gone"),
        ("session.failed", "input_failed", None),
    ]
    assert [shown[0] for shown in _the_write_of(events, "session.failed")] == ["session.failed"]
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    assert await world.state(session_id) == "failed"


async def test_a_report_while_an_unbindable_owner_is_bound_answers_the_input_s_address_once_and_fails_the_session(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, replies: SentReplies
) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    _owner_unbound_after_a_report(world, monkeypatch)

    sent = await _delivered(session_id, "hello")

    assert sent["turn"] is None
    await world.until_event(session_id, "session.failed")
    await until_commands_done(world, session_id, "input")
    events = await world.events(session_id)
    assert _dropped_and_failed(events) == [
        ("error", "engine_gone", None),
        ("input.dropped", None, "engine gone"),
        ("session.failed", "input_failed", None),
    ]
    assert [shown[0] for shown in _the_write_of(events, "session.failed")] == ["session.failed"]
    assert [(reply.reply_id, reply.line) for reply in replies.sent] == [
        (f"session-{session_id}-input-{sent['input_id']}", "unavailable")
    ]
    assert replies.command_states == [[(True, False)]]
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    assert await world.state(session_id) == "failed"
