"""An abort that could not end what it reached at once, a live drive turning it away or its process dying midway,
ends it on its redelivery, the run having parked again in between or not."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_kit.interactions import park_wait
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.interactions.park_wait import barrier_where_run_stands, kill

from ._park_drivers_support import NeutralDriver, Platform
from .test_park_abort import _abort, _resolution
from .test_park_wait import K1, K2, K3, one, platform, two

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


async def _parked_again(driver: NeutralDriver, member: str) -> None:
    """The run of step ``b``, driven as the abort comes, parks again on ``member`` as step ``b2`` once it is let go."""
    await driver.park_again("b", "b2", [member], None, over="b")


async def _ended_as(driver: NeutralDriver) -> str | None:
    record = await driver.index.read_resolution("b", "b2")
    return None if record is None else record.resolution


async def test_a_run_on_calls_alone_that_parks_again_with_no_waiter_left_ends_by_the_redelivered_abort(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", [K2], waiter=two.waiter(K1), under=K1)
    async with one.index.claim("b", "b"):
        with pytest.raises(DriveInProgressError):
            await _abort(K1)
    await _parked_again(one, K3)

    await _abort(K1)

    assert (one.ended, two.ended, await _ended_as(one)) == ([("b", "aborted")], [("a", "aborted")], "aborted")


async def test_a_run_asking_of_its_own_that_parks_again_is_ended_by_the_redelivered_kill_of_its_question(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("a", [K1])
    await one.park("b", ["q"], waiter=two.waiter(K1), under=K1)
    async with one.index.claim("b", "b"):
        await _abort(K1)
    await _parked_again(one, "q2")

    await platform.redeliver_abort("q")

    assert (one.ended, two.ended, await _ended_as(one)) == ([("b", "aborted")], [("a", "aborted")], "aborted")


async def test_a_step_aborted_while_driven_whose_run_parks_again_ends_the_new_step_and_tells_its_waiter(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("b", ["q"], waiter=two.waiter(K1), under=K1)
    async with one.index.claim("b", "b"):
        with pytest.raises(DriveInProgressError):
            await kill("q", "aborted", continuation_tool=one.continuation_tool, run_delivery_id=None)
    await _parked_again(one, "q2")

    await kill("q", "aborted", continuation_tool=one.continuation_tool, run_delivery_id=None)

    assert (one.ended, await _ended_as(one)) == ([("b", "aborted")], "aborted")
    assert [key for key, _payload in platform.fired] == [K1]
    assert [key for _end, key in platform.delivered] == [K1]


async def test_the_step_a_run_stands_on_is_read_through_each_re_park(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("b", ["q"])
    standing = await barrier_where_run_stands("q")
    assert standing is not None
    assert list(standing.expected) == ["q"]

    await one.park_again("b", "b2", ["q2"], None, over="b")
    await one.park_again("b", "b3", ["q3"], None, over="b2")

    standing = await barrier_where_run_stands("q")
    assert standing is not None
    assert list(standing.expected) == ["q3"]
    await kill("q3", "aborted", continuation_tool=one.continuation_tool, run_delivery_id=None)
    assert await barrier_where_run_stands("q") is None
    assert await barrier_where_run_stands("never parked") is None
