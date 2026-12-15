"""A question from its frame to its end: raised, refused, answered, and answered again."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Hashable
from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine.asks import Asks
from tai42_agents.claude_code.engine.delivery import Delivery
from tai42_agents.claude_code.engine.platform_waits import PlatformWaits
from tai42_agents.claude_code.engine.protocol import ABSENT, Absent, AnswerFrame, AskFrame, AskRaisedFrame

from ._asynchronous import asynchronous


class Clock:
    """The clock's two calls, recorded."""

    def __init__(self) -> None:
        self.told: list[tuple[Hashable, int | None]] = []
        self.failure: Exception | None = None

    def wait_on_platform(self, wait: Hashable, *, turn: int) -> None:
        if self.failure is not None:
            raise self.failure
        self.told.append((wait, turn))

    def platform_answered(self, wait: Hashable) -> None:
        self.told.append((wait, None))


def ask_frame(*, work_id: str | Absent = ABSENT) -> Callable[[int], AskFrame]:
    return lambda seq: AskFrame(seq=seq, turn=3, work_id=work_id, question="Go on?", answer_format="text")


def answer(ask_id: str, text: str) -> AnswerFrame:
    return AnswerFrame(id=text, ask_id=ask_id, outcome="answered", answer=text)


async def asked(asks: Asks, build: Callable[[int], AskFrame]) -> asyncio.Task[Any]:
    task = asyncio.create_task(asks.ask(build))
    await asyncio.sleep(0)
    return task


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def asks(clock: Clock) -> Asks:
    return Asks(
        delivery=Delivery(engine_id="life-1", max_body_bytes=262144, workspace=Path()),
        platform_waits=PlatformWaits(
            wait_on_platform=clock.wait_on_platform, platform_answered=clock.platform_answered
        ),
    )


@asynchronous
async def test_each_ask_ends_with_its_own_answer_and_the_clock_stands_until_then(asks: Asks, clock: Clock) -> None:
    first, second = await asked(asks, ask_frame()), await asked(asks, ask_frame())
    asks.take_raised(AskRaisedFrame(seq=2, ask_id="b"))
    asks.take_raised(AskRaisedFrame(seq=1, ask_id="a"))
    await asyncio.sleep(0)
    assert clock.told == [(1, 3), (2, 3)]
    assert asks.take_answer(answer("b", "yes")) is True
    assert await second == answer("b", "yes")
    assert not first.done()
    assert asks.take_answer(answer("a", "no")) is True
    assert await first == answer("a", "no")
    assert clock.told == [(1, 3), (2, 3), (2, None), (1, None)]


@asynchronous
async def test_an_ask_the_platform_refuses_ends_with_the_refusal(asks: Asks, clock: Clock) -> None:
    asking = await asked(asks, ask_frame())
    refusal = AskRaisedFrame(seq=1, error="the turn ended")
    asks.take_raised(refusal)
    assert await asking == refusal
    assert clock.told == [(1, 3), (1, None)]


@asynchronous
async def test_the_ask_of_background_work_stops_no_turns_clock(asks: Asks, clock: Clock) -> None:
    asking = await asked(asks, ask_frame(work_id="w"))
    assert clock.told == []
    asks.take_raised(AskRaisedFrame(seq=1, ask_id="a"))
    asks.take_answer(answer("a", "yes"))
    await asking


@asynchronous
async def test_an_answer_handed_again_or_to_an_asker_that_is_gone_changes_nothing(asks: Asks, clock: Clock) -> None:
    first, second = await asked(asks, ask_frame()), await asked(asks, ask_frame())
    asks.take_raised(AskRaisedFrame(seq=1, ask_id="a"))
    second.cancel()
    await asyncio.wait({second})
    assert clock.told[-1] == (2, None)
    asks.take_raised(AskRaisedFrame(seq=2, ask_id="b"))
    assert asks.take_answer(answer("b", "late")) is True
    assert asks.take_answer(answer("a", "yes")) is True
    assert asks.take_answer(answer("a", "again")) is True
    assert await first == answer("a", "yes")


def test_an_answer_to_no_ask_of_this_life_is_not_taken(asks: Asks) -> None:
    assert asks.take_answer(answer("z", "yes")) is False


@asynchronous
async def test_what_the_clock_raises_is_the_askers(asks: Asks, clock: Clock) -> None:
    clock.failure = OSError("no clock")
    with pytest.raises(OSError, match=r"^no clock$"):
        await asks.ask(ask_frame())
