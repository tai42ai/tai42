"""The run an aborted step alone waited on, on calls alone, ends though the first abort could not end it."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions import park_wait
from tai42_kit.interactions.park_index import DriveInProgressError

from ._park_drivers_support import NeutralDriver, Platform
from .test_park_abort import _abort, _resolution
from .test_park_wait import K1, K2, one, platform, two

__all__ = ["one", "platform", "two"]


async def test_a_run_on_calls_alone_that_is_driven_as_its_last_waiter_is_aborted_ends_by_the_redelivered_abort(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", [K2], waiter=two.waiter(K1), under=K1)
    async with one.index.claim("b", "b"):
        with pytest.raises(DriveInProgressError):
            await _abort(K1)
        assert one.asked_to_abort == [("b", "aborted")]

    await _abort(K1)

    assert (one.ended, two.ended) == ([("b", "aborted")], [("a", "aborted")])
    assert await _resolution(one, "b") == "aborted"


async def test_a_process_that_dies_between_the_removal_and_the_end_leaves_an_abort_that_ends_the_run(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    await two.park("a", [K1])
    await one.park("b", [K2], waiter=two.waiter(K1), under=K1)

    async def _dies(*_args: Any, **_named: Any) -> None:
        raise ConnectionError("the process died")

    with monkeypatch.context() as patched:
        patched.setattr(park_wait, "_end_left_run", _dies)
        with pytest.raises(ConnectionError):
            await _abort(K1)
    assert two.ended == []

    await _abort(K1)

    assert (one.ended, two.ended) == ([("b", "aborted")], [("a", "aborted")])
