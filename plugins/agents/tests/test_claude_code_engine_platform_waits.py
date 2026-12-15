"""A wait on the platform's answer: the turn's clock stands for it, and a wait of background work stops none."""

from __future__ import annotations

import asyncio
from collections.abc import Hashable

import pytest

from tai42_agents.claude_code.engine.platform_waits import PlatformWaits
from tai42_agents.claude_code.engine.protocol import ABSENT

from ._asynchronous import asynchronous


class Clock:
    """The clock's two calls, recorded, each raising where the test says."""

    def __init__(self) -> None:
        self.told: list[tuple[Hashable, int | None]] = []
        self.stop_failure: Exception | None = None
        self.go_on_failure: Exception | None = None

    def wait_on_platform(self, wait: Hashable, *, turn: int) -> None:
        if self.stop_failure is not None:
            raise self.stop_failure
        self.told.append((wait, turn))

    def platform_answered(self, wait: Hashable) -> None:
        if self.go_on_failure is not None:
            raise self.go_on_failure
        self.told.append((wait, None))


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def waits(clock: Clock) -> PlatformWaits:
    return PlatformWaits(wait_on_platform=clock.wait_on_platform, platform_answered=clock.platform_answered)


@asynchronous
async def test_the_turns_clock_stands_until_the_answer(waits: PlatformWaits, clock: Clock) -> None:
    answer = asyncio.get_running_loop().create_future()
    waiting = asyncio.create_task(waits.await_answer(answer, wait="w", turn=3, work_id=ABSENT))
    await asyncio.sleep(0)
    assert clock.told == [("w", 3)]
    answer.set_result("yes")
    assert await waiting == "yes"
    assert clock.told == [("w", 3), ("w", None)]


@asynchronous
async def test_a_wait_of_background_work_stops_no_clock(waits: PlatformWaits, clock: Clock) -> None:
    answer = asyncio.get_running_loop().create_future()
    answer.set_result("yes")
    assert await waits.await_answer(answer, wait="w", turn=3, work_id="r") == "yes"
    assert clock.told == []


@asynchronous
async def test_a_clock_that_cannot_stop_raises_before_any_wait(waits: PlatformWaits, clock: Clock) -> None:
    clock.stop_failure = OSError("no clock")
    answer = asyncio.get_running_loop().create_future()
    with pytest.raises(OSError, match=r"^no clock$"):
        await waits.await_answer(answer, wait="w", turn=3, work_id=ABSENT)
    assert clock.told == []


@asynchronous
async def test_the_clock_goes_on_after_an_answer_that_raises_or_a_cancel(waits: PlatformWaits, clock: Clock) -> None:
    failed = asyncio.get_running_loop().create_future()
    failed.set_exception(ConnectionError("gone"))
    with pytest.raises(ConnectionError, match=r"^gone$"):
        await waits.await_answer(failed, wait="a", turn=3, work_id=ABSENT)
    waiting = asyncio.create_task(
        waits.await_answer(asyncio.get_running_loop().create_future(), wait="b", turn=3, work_id=ABSENT)
    )
    await asyncio.sleep(0)
    waiting.cancel()
    await asyncio.wait({waiting})
    assert clock.told == [("a", 3), ("a", None), ("b", 3), ("b", None)]


@asynchronous
async def test_a_clock_that_cannot_go_on_raises_after_the_answer(waits: PlatformWaits, clock: Clock) -> None:
    clock.go_on_failure = OSError("stuck")
    answer = asyncio.get_running_loop().create_future()
    answer.set_result("yes")
    with pytest.raises(OSError, match=r"^stuck$"):
        await waits.await_answer(answer, wait="w", turn=3, work_id=ABSENT)
