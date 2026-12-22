"""An end begun in the background: the loop's release waits for it, side by side with the others, for a bounded time."""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest

from tai42_kit.clients import background_end
from tai42_kit.clients.background_end import end_in_background, wait_for_background_ends
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.time_testing import STAYS_CLEAR_S, park_until, poll_until


async def test_the_release_waits_for_every_end_of_its_loop():
    released = [asyncio.Event(), asyncio.Event()]
    ended: list[int] = []

    async def end(number: int) -> None:
        await park_until(released[number])
        ended.append(number)

    for number in range(2):
        end_in_background(end(number), what=f"end {number}")
    release = asyncio.create_task(release_loop_bound_resources())
    released[0].set()
    await poll_until(lambda: ended == [0])
    assert not release.done()
    released[1].set()
    await release
    assert ended == [0, 1]


async def test_an_end_begun_while_the_release_waits_is_waited_for_too():
    released = {"first": asyncio.Event(), "second": asyncio.Event()}
    ended: list[str] = []

    async def end(name: str) -> None:
        await park_until(released[name])
        ended.append(name)

    end_in_background(end("first"), what="the first end")
    waiting = asyncio.create_task(wait_for_background_ends())
    await asyncio.sleep(0)  # the wait now holds the first end alone
    end_in_background(end("second"), what="the second end")
    released["first"].set()
    await poll_until(lambda: ended == ["first"])
    await asyncio.sleep(STAYS_CLEAR_S)
    assert not waiting.done()
    released["second"].set()
    await waiting
    assert ended == ["first", "second"]


async def test_the_wait_leaves_another_loops_end_running():
    begun, release_it = threading.Event(), threading.Event()
    ended: list[str] = []

    async def other_loop() -> None:
        async def end() -> None:
            await poll_until(release_it.is_set)
            ended.append("other")

        end_in_background(end(), what="the other loop's end")
        begun.set()
        await wait_for_background_ends()

    other = threading.Thread(target=asyncio.run, args=(other_loop(),))
    other.start()
    try:
        await poll_until(begun.is_set)
        await wait_for_background_ends()
        assert ended == []
    finally:
        release_it.set()
        await poll_until(lambda: not other.is_alive())
    assert ended == ["other"]


async def test_the_ends_run_side_by_side():
    met: list[str] = []

    async def end(name: str) -> None:
        met.append(name)
        await poll_until(lambda: len(met) == 2)

    end_in_background(end("one"), what="one end")
    end_in_background(end("another"), what="another end")
    await wait_for_background_ends()
    assert met == ["one", "another"]


async def test_an_end_past_the_bound_is_named_in_the_error_and_left_running(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(background_end, "_BOUND_SECONDS", 0.01)
    released = asyncio.Event()
    ended = asyncio.Event()

    async def end() -> None:
        await park_until(released)
        ended.set()

    end_in_background(end(), what="ending the stuck server")
    with pytest.raises(TimeoutError, match="ending the stuck server"):
        await release_loop_bound_resources()
    assert not ended.is_set()
    released.set()
    await poll_until(ended.is_set)


async def test_a_failed_end_is_logged_and_a_cancelled_one_is_silent(caplog: pytest.LogCaptureFixture):
    async def fails() -> None:
        raise OSError("end boom")

    async def cancelled() -> None:
        raise asyncio.CancelledError

    with caplog.at_level(logging.DEBUG, logger=background_end.__name__):
        end_in_background(fails(), what="the failing end")
        end_in_background(cancelled(), what="the cancelled end")
        await wait_for_background_ends()
    # A callback that raises is logged by asyncio, so every logger's errors count.
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.name == background_end.__name__
    assert "the failing end" in record.getMessage()
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], OSError)
