"""A runaway jq evaluation runs in its worker process while the caller's loop keeps serving, and its budget kills it."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from tai42_kit.process_testing import loop_serves_while_a_descendant_computes
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.data.jq_errors import JqBudgetExceededError
from tai42_kit.utils.data.jq_util import run_jq_bounded, run_jq_first

pytestmark = pytest.mark.usefixtures("empty_jq_library")

_NEVER_ENDS = "last(range(1e18))"

# The budget also counts a cold worker's import of the job, so only a program that never ends runs under it.
_BUDGET_S = 0.2
_KILLED_AT_THE_BUDGET = rf"exceeded {_BUDGET_S}s \(JQ_TIMEOUT_SECONDS\)"


def _first(expression: str) -> Awaitable[object]:
    return run_jq_first(expression, None)


def _bounded(expression: str) -> Awaitable[object]:
    return run_jq_bounded(expression, None, limit=1)


@pytest.fixture
def jq_budget(monkeypatch: pytest.MonkeyPatch):
    """Set the jq budget to the seconds given, for the test's life."""

    def set_budget(seconds: float) -> None:
        monkeypatch.setenv("JQ_TIMEOUT_SECONDS", str(seconds))
        reset_all_settings()

    yield set_budget
    reset_all_settings()


@pytest.mark.parametrize("evaluate", [_first, _bounded], ids=["first", "bounded"])
async def test_a_runaway_evaluation_leaves_the_loop_serving(
    jq_budget: Callable[[float], None], evaluate: Callable[[str], Awaitable[object]]
) -> None:
    # A budget the evaluation never reaches in the test's life: the test ends it.
    jq_budget(1.5 * WAIT_TIMEOUT_S)
    assert await evaluate("1") == (1 if evaluate is _first else [1])
    job = asyncio.ensure_future(evaluate(_NEVER_ENDS))
    try:
        assert await loop_serves_while_a_descendant_computes(job)
    finally:
        job.cancel()
        await poll_until(job.done)


async def test_a_runaway_first_evaluation_is_killed_at_its_budget(jq_budget: Callable[[float], None]) -> None:
    jq_budget(_BUDGET_S)
    with pytest.raises(JqBudgetExceededError, match=_KILLED_AT_THE_BUDGET):
        await run_jq_first(_NEVER_ENDS, None)

    # A budget no evaluation reaches in the test's life: the worker that replaced the killed one serves.
    jq_budget(WAIT_TIMEOUT_S)
    assert await run_jq_first(".a", {"a": 2}) == 2


async def test_a_runaway_bounded_evaluation_is_killed_at_its_budget(jq_budget: Callable[[float], None]) -> None:
    jq_budget(_BUDGET_S)
    with pytest.raises(JqBudgetExceededError, match=_KILLED_AT_THE_BUDGET):
        await run_jq_bounded(_NEVER_ENDS, None, limit=1)

    jq_budget(WAIT_TIMEOUT_S)
    assert await run_jq_bounded(".[]", [3, 4], limit=2) == [3, 4]
