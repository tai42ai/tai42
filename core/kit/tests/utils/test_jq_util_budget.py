"""The jq budget kills a runaway evaluation in its worker process while the caller's loop keeps serving."""

import time
from collections.abc import Awaitable

import pytest

pytest.importorskip("jq")

from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError
from tai42_kit.utils.data.jq_util import run_jq_bounded, run_jq_first

from ..compute.heartbeat import tick_ratio  # noqa: TID252 shared with the compute tests

_TICK = 0.01
_NEVER_ENDS = "last(range(1e18))"


async def _budget_exceeded(job: Awaitable[object]) -> None:
    """Await ``job``, which must exceed its jq budget and be answered within a second."""
    started = time.monotonic()
    with pytest.raises(JqBudgetExceededError, match="JQ_TIMEOUT_SECONDS"):
        await job
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, f"the budget answered after {elapsed:.2f}s"


async def _tick_ratio(job: Awaitable[object]) -> float:
    """Await ``job`` (expected to exceed its jq budget) while a heartbeat ticks; return the delivered tick ratio."""
    _, ratio = await tick_ratio(_budget_exceeded(job), tick=_TICK)
    return ratio


@pytest.fixture
def short_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("JQ_TIMEOUT_SECONDS", "0.2")
    reset_all_settings()
    yield
    reset_all_settings()


async def test_a_runaway_first_evaluation_times_out_while_the_loop_ticks(short_budget) -> None:
    assert await run_jq_first(".a", {"a": 1}) == 1

    ratio = await _tick_ratio(run_jq_first(_NEVER_ENDS, None))

    assert ratio >= 0.8
    assert await run_jq_first(".a", {"a": 2}) == 2


async def test_a_runaway_bounded_evaluation_times_out_while_the_loop_ticks(short_budget) -> None:
    assert await run_jq_bounded(".[]", [1], limit=1) == [1]

    ratio = await _tick_ratio(run_jq_bounded(_NEVER_ENDS, None, limit=1))

    assert ratio >= 0.8
    assert await run_jq_bounded(".[]", [3, 4], limit=2) == [3, 4]
