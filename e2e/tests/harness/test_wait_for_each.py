"""The stream wait returns the first item its judge answers, names the last item at its deadline and where its source
ends, and closes its source on every way out."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable

import pytest

from tai42_e2e.waiting import WaitTimeoutError, wait_for_each_async


class _Source:
    """A source of the items given, then, with ``hang``, one that never comes; it records its close."""

    def __init__(self, items: list[int], *, hang: bool) -> None:
        self.items = items
        self.hang = hang
        self.closed = False

    async def run(self) -> AsyncGenerator[int]:
        try:
            for item in self.items:
                yield item
            if self.hang:
                await asyncio.Event().wait()
        finally:
            self.closed = True


def _above(bound: int) -> Callable[[int], str | None]:
    return lambda item: f"got {item}" if item > bound else None


async def test_the_first_item_its_judge_answers_is_returned_and_the_source_closed() -> None:
    source = _Source([1, 2, 3, 4], hang=True)
    assert await wait_for_each_async(source.run(), _above(2), deadline=5.0) == "got 3"
    assert source.closed


async def test_a_judge_s_falsy_answer_other_than_none_is_an_answer() -> None:
    source = _Source([0, 1], hang=True)
    assert await wait_for_each_async(source.run(), lambda item: "", deadline=5.0) == ""


async def test_the_deadline_raises_naming_the_last_item_and_closes_the_source() -> None:
    source = _Source([1, 2], hang=True)
    with pytest.raises(WaitTimeoutError, match=r"^never above 5 \(after 0\.2s; last result: 2\)$"):
        await wait_for_each_async(source.run(), _above(5), deadline=0.2, message="never above 5")
    assert source.closed


async def test_a_source_that_ends_first_raises_naming_its_end_and_the_last_item() -> None:
    source = _Source([1, 2], hang=False)
    with pytest.raises(AssertionError, match=r"^never above 5: its source ended \(after .*s; last result: 2\)$"):
        await wait_for_each_async(source.run(), _above(5), deadline=5.0, message="never above 5")
    assert source.closed
