"""A turn's end during the conversion of its files, on a REAL Postgres and Redis, on a turn no route brought.

Stop, a forced close and an expiry end the running tool and the turn, wait for the tool's end, and leave the file
with no outcome and the agent not run; so does the loss of the turn's holder, whose next holder converts nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, ResolvedInput, SessionRuntime
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.media_formats import convert
from tai42_skeleton.operations.sessions import close_session, stop_session
from tai42_skeleton.sessions.actor import turn_conversion, turns
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS

from ..media_formats._converting import TO_TEXT
from ._converting_world import PRINCIPAL, Converting, converting_world
from .conftest import (
    SessionWorld,
    call_held_between,
    commands_taken_and_done,
    hold_ended,
    holder_lost,
    moment_past,
    taken_by_the_next_holder,
    turn_row,
    until_commands_done,
    walked,
)

pytestmark = pytest.mark.integration

_DOOR = "media-conversion"


class _Waiting:
    """What the tool does: it answers each source but ``waits_on``'s, on which it waits until it is cancelled.

    ``cancelled`` is set at the cancel, and the tool ends once ``let_go`` is.
    """

    def __init__(self, waits_on: str) -> None:
        self.waits_on = waits_on
        self.begun = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.let_go = asyncio.Event()
        self.let_go.set()

    async def __call__(self, source: str) -> str:
        if not source.endswith(self.waits_on):
            return "the text"
        self.begun.set()
        try:
            await park_until(asyncio.Event())
        except asyncio.CancelledError:
            self.cancelled.set()
            await park_until(self.let_go)
            raise
        raise AssertionError("the tool's wait was released")


@pytest.fixture
async def converting(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Converting]:
    async with converting_world(world, monkeypatch) as served:
        yield served


@pytest.fixture
def placed(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The number of each turn whose files began to be placed."""
    numbers: list[int] = []
    place = turns.resolve_attachments

    async def noted(held: Any, number: int, *args: Any) -> ResolvedInput:
        numbers.append(number)
        return await place(held, number, *args)

    monkeypatch.setattr(turns, "resolve_attachments", noted)
    return numbers


async def _expired(session_id: str) -> None:
    await moment_past(session_id, "expires_at")
    await walked(session_id)


async def _force_closed(session_id: str) -> None:
    await close_session(session_id, force=True)


async def _stopped(session_id: str) -> None:
    assert await stop_session(session_id) == {"turn": 1}


async def _waiting_turn(converting: Converting, *earlier: str) -> tuple[str, str, _Waiting]:
    """A session whose first turn waits on the conversion of its last file: its id, that file and the tool's wait."""
    session_id = await converting.world.opened(agent=converting.agent)
    media_id = await converting.upload()
    waiting = _Waiting(media_id)
    converting.answer = waiting
    await converting.send(session_id, *earlier, media_id)
    await wait_reached(waiting.begun, "the conversion of the file")
    return session_id, media_id, waiting


async def _aborted(converting: Converting, *earlier: str) -> None:
    """Wait for the tool's runs to be those of ``earlier`` outcomes, then one ``aborted``."""
    expected = [(_DOOR, PRINCIPAL, outcome) for outcome in (*earlier, "aborted")]

    async def recorded() -> bool:
        return await converting.runs() == expected

    await poll_until(recorded)


@pytest.mark.parametrize(
    ("end", "ends_with"),
    [
        pytest.param(_stopped, None, id="stop"),
        pytest.param(_force_closed, "session.closed", id="forced-close"),
        pytest.param(_expired, "session.expired", id="expiry"),
    ],
)
async def test_the_turn_s_end_during_its_conversion_ends_the_tool_and_the_agent_never_runs_on_the_input(
    converting: Converting,
    placed: list[int],
    caplog: pytest.LogCaptureFixture,
    end: Callable[[str], Awaitable[None]],
    ends_with: str | None,
) -> None:
    world = converting.world
    before = await converting.upload()
    session_id, media_id, waiting = await _waiting_turn(converting, before)
    behind = await world.send(session_id, "next")
    assert behind["turn"] is None

    await end(session_id)
    (ended, *_) = await world.until_event(session_id, "turn.ended")

    assert waiting.cancelled.is_set()
    assert (ended.turn, ended.data["stopped"]) == (1, True)
    assert (await turn_row(session_id, 1)).outcome == "aborted"
    await _aborted(converting, "success")
    if ends_with is None:
        await world.until_event(session_id, "turn.ended", count=2)
        assert [handed.text for handed in world.kind.inputs] == ["next"]
        assert placed == [2]
    else:
        await world.until_event(session_id, ends_with)
        assert world.kind.inputs == []
        assert placed == []
    assert await converting.outcome(media_id) is None
    assert await converting.result(before) == b"the text"
    received = [event.data["text"] for event in await world.events_named(session_id, "input.received")]
    assert received == ["see the file", "next"]
    assert await world.events_named(session_id, "error") == []
    assert len(converting.ran) == 2
    assert [record.getMessage() for record in caplog.records if record.name == convert.__name__] == []


async def test_a_stop_waits_for_the_end_of_the_converting_tool(converting: Converting) -> None:
    world = converting.world
    session_id, _, waiting = await _waiting_turn(converting)
    waiting.let_go.clear()

    await _stopped(session_id)
    await wait_reached(waiting.cancelled, "the tool's cancel")
    assert await world.events_named(session_id, "turn.ended") == []
    assert "interrupt" not in world.kind.calls

    waiting.let_go.set()
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    await until_commands_done(world, session_id, "stop")
    assert await commands_taken_and_done(session_id, "stop") == [(True, True)]
    await world.idle(session_id)


async def test_a_turn_stopped_before_its_conversion_begins_none(
    converting: Converting, placed: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    world = converting.world
    reading, released = asyncio.Event(), asyncio.Event()
    read = turn_conversion.stored_template_ownership
    monkeypatch.setattr(turn_conversion, "stored_template_ownership", call_held_between(reading, released, read))
    session_id = await world.opened(agent=converting.agent)
    media_id = await converting.upload()
    await converting.send(session_id, media_id)
    await wait_reached(reading, "the read of the template's owner")

    await _stopped(session_id)
    await until_commands_done(world, session_id, "stop")
    released.set()
    (ended,) = await world.until_event(session_id, "turn.ended")

    assert ended.data["stopped"] is True
    assert (converting.calls, converting.ran, placed, world.kind.inputs) == ([], [], [], [])
    assert await converting.outcome(media_id) is None


async def test_a_holder_lost_during_the_conversion_ends_the_tool_and_the_next_holder_converts_nothing(
    converting: Converting, placed: list[int]
) -> None:
    async def idle(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "idle"

    world = converting.world
    session_id, media_id, waiting = await _waiting_turn(converting)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)
    assert waiting.cancelled.is_set()
    assert await world.events_named(session_id, "turn.ended") == []

    world.kind.attach = idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")

    assert ended.data["cause"] == "worker lost"
    assert await converting.outcome(media_id) is None
    assert [call.lines for call in converting.calls] == [[TO_TEXT]]
    assert (len(converting.ran), placed, world.kind.inputs) == (1, [], [])


async def test_a_conversion_that_cannot_reach_its_store_fails_the_turn_and_the_session_goes_on(
    converting: Converting, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = converting.world
    converts = turn_conversion.convert_files

    async def unreachable(*_args: Any) -> frozenset[str]:
        raise ConnectionError("the file store went away")

    monkeypatch.setattr(turn_conversion, "convert_files", unreachable)
    session_id = await world.opened(agent=converting.agent)
    with caplog.at_level(logging.ERROR):
        await converting.send(session_id, await converting.upload())
        await world.until_event(session_id, "turn.ended")
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_failed", "message": "the file store went away", "fails_turn": True}
    assert [record for record in caplog.records if "its holder failed" in record.getMessage()] == []

    monkeypatch.setattr(turn_conversion, "convert_files", converts)
    await converting.send(session_id, await converting.upload(), text="again")
    await world.until_event(session_id, "turn.ended", count=2)
    assert [handed.text for handed in world.kind.inputs] == ["again"]
