"""In which chained calls a parked run is nested, read from its steps over two neutral drivers with an index each."""

from __future__ import annotations

import pytest
from tai42_contract.interactions import (
    chained_lineage,
    get_chained_resume,
    reset_chained_resume,
    set_chained_resume,
)

from tai42_kit.interactions.park_nesting import nested_in_step, nesting_of

from ._park_drivers_support import NeutralDriver
from .test_park_wait import K1, K2, K3, end_of, one, platform, two

__all__ = ["one", "platform", "two"]

pytestmark = pytest.mark.usefixtures("platform")


async def test_a_run_is_nested_in_every_call_above_it_across_indexes_outermost_first(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("top", [K1, "q"])
    await two.park("mid", [K2], under=K1)
    await one.park("deep", ["r"], under=K2)

    assert await nesting_of(one.index, "deep", "deep") == (K1, K2)
    assert await nesting_of(two.index, "mid", "mid") == (K1,)
    assert await nesting_of(one.index, "top", "top") == ()


async def test_a_run_is_nested_as_before_where_a_run_above_it_ended(one: NeutralDriver, two: NeutralDriver) -> None:
    await one.park("top", [K1])
    await two.park("mid", [K2], under=K1)
    await one.park("deep", ["r"], under=K2)
    await end_of(two, "mid")

    assert await nesting_of(one.index, "deep", "deep") == (K1, K2)
    await end_of(one, "deep")
    assert await nesting_of(one.index, "deep", "deep") == (K1, K2)


async def test_a_call_no_step_waits_for_is_the_outermost_one_known(one: NeutralDriver, two: NeutralDriver) -> None:
    await one.park("deep", ["r"], under=K2)
    assert await nesting_of(one.index, "deep", "deep") == (K2,)

    await two.index.detach([K2], expiry_ats=[None])
    assert await nesting_of(one.index, "deep", "deep") == (K2,)
    assert await nesting_of(one.index, "gone", "gone") == ()


async def test_steps_that_name_each_other_are_walked_once(one: NeutralDriver, two: NeutralDriver) -> None:
    await one.park("a", [K1], under=K2)
    await two.park("b", [K2], under=K1)

    assert await nesting_of(one.index, "a", "a") == (K1, K2)


async def test_a_drive_of_a_step_stands_in_its_runs_nesting_and_under_no_routing(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("top", [K1])
    await two.park("mid", ["q"], under=K1)
    surrounding = one.waiter(K3).routing
    token = set_chained_resume(surrounding)
    try:
        async with nested_in_step(two.index, "mid", "mid"):
            assert (chained_lineage(), get_chained_resume()) == ((K1,), None)
        assert get_chained_resume() == surrounding
    finally:
        reset_chained_resume(token)
