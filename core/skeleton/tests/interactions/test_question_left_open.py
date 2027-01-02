"""What a run's state updates read where it ends and leaves a question below it open.

The run a door starts holds a binding that keeps the result it reads. A question asked below it carries that binding:
where the run hands the question on as its own pause, the updates read the end the question reaches; where the run ends
on its own, well, failed or stopped, the updates read that end alone, and the question's end writes nothing of them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp import Client
from tai42_contract.conversations import TurnSupersededError
from tai42_contract.interactions import (
    RunEnd,
    RunEndRecord,
    SuspendedInteraction,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.app.instance import app
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.tools import door_run as door_run_module

from .._fakes.mcp_surface import clean_server
from ._recorded_states_platform import (
    RecordedStatesPlatform,
    a_caller_that_resumes_with,
    recorded_states_platform,
    writes_its_result,
    written,
)

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "door_context"),
    pytest.mark.usefixtures(clean_server.__name__),
]

OWN_END = "the holder's end"
LEFT_END = "the left run's end"


@dataclass
class _Holder:
    """A bound run that starts a tool which asks a person, and what became of the question."""

    platform: RecordedStatesPlatform
    asked: list[str] = field(default_factory=list)
    records: list[RunEndRecord] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)

    async def serve(
        self,
        then: Callable[[SuspendedInteraction], Awaitable[Any]],
        *,
        asks_again: bool = False,
        settles_by_record: bool = False,
    ) -> None:
        """Register ``holds``, which asks below it and goes on with ``then``.

        The question's resume ends its run at once, after one more question with ``asks_again``, by the record its
        driver kept with ``settles_by_record``.
        """

        async def ask_a_person() -> SuspendedInteraction:
            driver = set_resume_continuation_tool("resume_tool")
            try:
                parked = await ask("ok?", mode="async", expiry_at=datetime.now(UTC) + timedelta(hours=1))
                self.records.append(app.interactions.capture_run_end_record())
            finally:
                reset_resume_continuation_tool(driver)
            assert isinstance(parked, SuspendedInteraction)
            self.asked.append(parked.interaction_id)
            return parked

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def resume_tool(interaction_id: str, ask_result: dict, answered_by: str) -> Any:
            """Go on with the run that asked."""
            self.resumed.append(interaction_id)
            if asks_again and len(self.resumed) == 1:
                return await ask_a_person()
            if not settles_by_record:
                return LEFT_END
            [record] = self.records
            with app.interactions.run_end_record_bound(record):
                settled = await app.interactions.settle_run_end(LEFT_END)
            return RunEnd(run_delivery_id=record.run_delivery_id, result=settled)

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def asks() -> Any:
            """Ask a person."""
            return await ask_a_person()

        @app.tools.tool(force=True, meta={TOOL_META_PAUSES: True})
        async def holds() -> Any:
            """Start the tool that asks, and go on."""
            return await then(await app.tools.run_tool("asks", {}))

        await app.preset_manager.register(
            "holds_bound", "holds", {}, [], "A holder.", state_binding=writes_its_result(), version=1
        )

    async def started(self) -> Any:
        """Start the run at a door."""
        with a_caller_that_resumes_with("resume_tool"):
            return await app.tools.run_tool("holds_bound", {})

    async def answer_all(self) -> None:
        """Answer every question asked, those a resume asks among them, until none is open or owed."""
        for interaction_id in self.asked:
            question = await self.platform.question(interaction_id)
            await self.platform.answer(question)
            assert not await self.platform.owed(question)
        assert self.resumed == self.asked


async def _ends_on_its_own(_question: SuspendedInteraction) -> str:
    return OWN_END


async def _fails(_question: SuspendedInteraction) -> str:
    raise ValueError("the holder broke")


async def _hands_it_on(question: SuspendedInteraction) -> SuspendedInteraction:
    return question


@pytest.fixture
async def platform(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any
) -> AsyncIterator[RecordedStatesPlatform]:
    async with recorded_states_platform(monkeypatch, fake_redis, fake_client_ctx) as started:
        yield started


@pytest.fixture
def holder(platform: RecordedStatesPlatform) -> _Holder:
    return _Holder(platform)


_DRIVERS = pytest.mark.parametrize(
    "driver", [{}, {"asks_again": True}, {"settles_by_record": True}], ids=["ends", "asks again", "settles by a record"]
)


@_DRIVERS
async def test_a_run_that_ended_well_keeps_its_own_write(
    platform: RecordedStatesPlatform, holder: _Holder, driver: dict[str, bool]
) -> None:
    await holder.serve(_ends_on_its_own, **driver)

    assert await holder.started() == OWN_END
    await holder.answer_all()

    assert platform.states.applies == written(OWN_END)


@_DRIVERS
async def test_a_failed_run_writes_nothing_and_fails_with_its_own_error(
    platform: RecordedStatesPlatform, holder: _Holder, driver: dict[str, bool]
) -> None:
    await holder.serve(_fails, **driver)

    with pytest.raises(ValueError, match=r"^the holder broke$"):
        await holder.started()
    await holder.answer_all()

    assert platform.states.applies == []


@_DRIVERS
async def test_a_run_that_hands_the_question_on_writes_the_end_the_question_reaches(
    platform: RecordedStatesPlatform, holder: _Holder, driver: dict[str, bool]
) -> None:
    await holder.serve(_hands_it_on, **driver)

    assert isinstance(await holder.started(), SuspendedInteraction)
    assert platform.states.applies == []
    await holder.answer_all()

    assert platform.states.applies == written(LEFT_END)


@pytest.mark.usefixtures("park_drivers_isolated")
@pytest.mark.parametrize(
    ("then", "writes"), [(_ends_on_its_own, written(OWN_END)), (_hands_it_on, written(LEFT_END))], ids=["ends", "waits"]
)
async def test_a_question_given_up_on_writes_for_the_run_that_waits_on_it_alone(
    platform: RecordedStatesPlatform, holder: _Holder, then: Any, writes: list[Any]
) -> None:
    await holder.serve(then)
    await holder.started()
    [left] = holder.asked

    assert await platform.give_up(await platform.question(left), LEFT_END) == [left]

    assert platform.states.applies == writes


async def test_a_run_whose_own_update_failed_leaves_its_set_to_no_later_end(
    platform: RecordedStatesPlatform, holder: _Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await holder.serve(_ends_on_its_own)

    async def _refused(*_writes: Any, **_held: Any) -> None:
        raise ConnectionError("the store refused the write")

    with monkeypatch.context() as refusing:
        refusing.setattr(app._states_facet, "enqueue_batch", _refused)
        with pytest.raises(ConnectionError, match="the store refused the write"):
            await holder.started()
    await holder.answer_all()

    assert platform.states.applies == []


async def test_a_failed_run_whose_set_cannot_be_closed_fails_with_its_own_error_and_says_so(
    holder: _Holder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await holder.serve(_fails)

    async def _out_of_reach(_set_key: str) -> None:
        raise ConnectionError("the store is out of reach")

    monkeypatch.setattr(app._states_facet, "record_write_set", _out_of_reach)

    with caplog.at_level(logging.ERROR), pytest.raises(ValueError, match="the holder broke") as raised:
        await holder.started()

    [note] = raised.value.__notes__
    assert "the store is out of reach" in note
    assert "are not closed; a question it left open may write them" in caplog.text


def _runs_until_stopped(reached: asyncio.Event) -> Callable[[SuspendedInteraction], Awaitable[Any]]:
    """Go on with no end of its own, ``reached`` once the question is left."""

    async def _runs_on(_question: SuspendedInteraction) -> None:
        reached.set()
        await park_until(asyncio.Event())

    return _runs_on


async def _cancelled_once(reached: asyncio.Event, running: asyncio.Task[Any]) -> None:
    """Cancel ``running`` once it ``reached`` its question, and see it end cancelled."""
    await wait_reached(reached, "the point the run is cancelled at")
    running.cancel("the caller went away")
    with pytest.raises(asyncio.CancelledError, match="the caller went away"):
        await running


async def test_a_cancelled_run_writes_nothing(platform: RecordedStatesPlatform, holder: _Holder) -> None:
    left = asyncio.Event()
    await holder.serve(_runs_until_stopped(left))

    await _cancelled_once(left, asyncio.create_task(holder.started()))
    await holder.answer_all()

    assert platform.states.applies == []


async def test_a_run_handed_over_to_a_newer_turn_writes_nothing(
    platform: RecordedStatesPlatform, holder: _Holder
) -> None:
    handed_over = TurnSupersededError("m-2")

    async def _hands_over(_question: SuspendedInteraction) -> None:
        raise handed_over

    await holder.serve(_hands_over)

    with pytest.raises(TurnSupersededError) as raised:
        await holder.started()
    await holder.answer_all()

    assert raised.value is handed_over
    assert platform.states.applies == []


async def test_a_close_ends_though_its_run_is_cancelled_again(
    platform: RecordedStatesPlatform, holder: _Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    left, closing, closes = asyncio.Event(), asyncio.Event(), asyncio.Event()
    await holder.serve(_runs_until_stopped(left))

    async def _slow(set_key: str) -> None:
        closing.set()
        await park_until(closes)
        await platform.states.record_write_set(set_key)

    monkeypatch.setattr(app._states_facet, "record_write_set", _slow)
    running = asyncio.create_task(holder.started())
    await wait_reached(left, "the question left below the run")
    running.cancel("the caller went away")
    await wait_reached(closing, "the close of the update set")
    running.cancel("again")
    closes.set()
    with pytest.raises(asyncio.CancelledError, match="the caller went away"):
        await running
    await holder.answer_all()

    assert platform.states.applies == []


async def test_a_run_cancelled_while_it_ends_well_closes_its_set(
    platform: RecordedStatesPlatform, holder: _Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    closing = asyncio.Event()
    await holder.serve(_ends_on_its_own)

    async def _first_never_ends(set_key: str) -> None:
        if not closing.is_set():
            closing.set()
            await park_until(asyncio.Event())
        await platform.states.record_write_set(set_key)

    monkeypatch.setattr(app._states_facet, "record_write_set", _first_never_ends)

    await _cancelled_once(closing, asyncio.create_task(holder.started()))
    await holder.answer_all()

    assert platform.states.applies == []


@pytest.mark.parametrize("ends", ["fails", "runs past its limit"])
async def test_a_cancelled_run_whose_set_is_not_closed_still_ends_cancelled(
    holder: _Holder, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ends: str
) -> None:
    left = asyncio.Event()
    await holder.serve(_runs_until_stopped(left))

    async def _not_closed(_set_key: str) -> None:
        if ends == "fails":
            raise ConnectionError("the store is out of reach")
        await park_until(asyncio.Event())

    monkeypatch.setattr(app._states_facet, "record_write_set", _not_closed)
    monkeypatch.setattr(door_run_module, "_CLOSE_TIMEOUT_SECONDS", 0.05)

    with caplog.at_level(logging.ERROR):
        await _cancelled_once(left, asyncio.create_task(holder.started()))

    assert "are not closed; a question it left open may write them" in caplog.text


@pytest.mark.parametrize(
    ("then", "is_error", "writes"),
    [
        (_ends_on_its_own, False, written(OWN_END)),
        (_fails, True, []),
        (_hands_it_on, False, written(LEFT_END)),
    ],
    ids=["ends", "fails", "waits"],
)
async def test_a_run_started_over_mcp_writes_its_own_end_alone(
    platform: RecordedStatesPlatform, holder: _Holder, then: Any, is_error: bool, writes: list[Any]
) -> None:
    await holder.serve(then)

    with a_caller_that_resumes_with("resume_tool"):
        async with Client(app._fast_mcp) as client:
            answered = await client.call_tool("holds_bound", {}, raise_on_error=False)
    assert answered.is_error is is_error
    await holder.answer_all()

    assert platform.states.applies == writes
