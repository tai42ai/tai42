"""The turn budget's window: the turn's bound cuts it, a nested call runs under it, and its cut is named once."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator

import pytest
from tai42_contract.tools import ToolRetryBackoff
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.run_bound import bounded_run, run_bound

from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.tools.retry import dispatch_with_retry
from tai42_skeleton.tools.turn_budget import spent_budget_error, turn_budget

from .conftest import retry_policy


@pytest.fixture
def turn_timeout(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Set the turn budget's seconds; the settings are read afresh after the test."""

    def set_timeout(seconds: str) -> None:
        monkeypatch.setenv("TAI_TURN_TIMEOUT_SECONDS", seconds)
        reset_all_settings()

    yield set_timeout
    monkeypatch.undo()
    reset_all_settings()


@pytest.fixture
def short_turns(turn_timeout: Callable[[str], None]) -> None:
    """A turn budget of a tenth of a second."""
    turn_timeout("0.1")


async def test_a_turn_that_does_not_handle_its_cut_fails_naming_the_budget(short_turns: None) -> None:
    seen: list[TurnTimeoutError | None] = []

    async def unhandled_turn() -> None:
        async with turn_budget():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError as cut:
                seen.append(spent_budget_error(cut))
                raise

    with pytest.raises(TurnTimeoutError, match=r"turn exceeded the 0\.1s turn timeout$"):
        await unhandled_turn()

    assert len(seen) == 1
    assert isinstance(seen[0], TurnTimeoutError)
    assert str(seen[0]) == "turn exceeded the 0.1s turn timeout"


async def test_a_turn_that_handles_its_cut_leaves_with_its_own_error(short_turns: None) -> None:
    async def handled_turn() -> None:
        async with turn_budget():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                bound = run_bound()
                assert bound is not None
                assert bound.timed_out() is True
                raise RuntimeError("the turn's own failure") from None

    with pytest.raises(RuntimeError, match="the turn's own failure"):
        await handled_turn()


async def test_a_nested_turn_runs_under_the_outer_window(short_turns: None) -> None:
    assert run_bound() is None
    async with turn_budget():
        outer = run_bound()
        assert outer is not None
        async with turn_budget():
            assert run_bound() is outer
        assert run_bound() is outer
    assert run_bound() is None


async def test_a_turn_inside_a_run_cut_sooner_never_claims_that_cut(turn_timeout: Callable[[str], None]) -> None:
    turn_timeout("5")
    own = TimeoutError("the work's own")
    seen: list[TurnTimeoutError | None] = []

    async def turn_in_a_sooner_run() -> None:
        async with bounded_run(0.2) as bound, turn_budget():
            assert run_bound() is bound
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError as cut:
                seen.append(spent_budget_error(cut))
                raise own from None

    with pytest.raises(TimeoutError) as raised:
        await turn_in_a_sooner_run()

    assert raised.value is own
    assert seen == [None]


async def test_a_body_whose_turn_is_spent_is_not_run_again(short_turns: None) -> None:
    runs = 0
    quick = retry_policy(backoff=ToolRetryBackoff(initial_seconds=0.001))

    async def cut_into_a_retryable_error() -> None:
        nonlocal runs
        runs += 1
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            raise ConnectionError("the service went away") from None

    async def turn() -> None:
        async with turn_budget():
            await dispatch_with_retry("fetch", quick, cut_into_a_retryable_error)

    with pytest.raises(ConnectionError, match="the service went away"):
        await turn()

    assert runs == 1
