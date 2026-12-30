"""The turn budget's window: the turn's bound cuts it, a nested call runs under it, and its cut is named once."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.tools import TOOL_META_TURN_TIMEOUT_SECONDS, ToolRetryBackoff
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.detached_util import mark_detached_run, reset_detached_run
from tai42_kit.utils.run_bound import bounded_run, run_bound

from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.tools.binding import UnknownToolError
from tai42_skeleton.tools.binding.resolution import _ResolutionMixin
from tai42_skeleton.tools.retry import dispatch_with_retry
from tai42_skeleton.tools.turn_budget import spent_budget_error, turn_budget

from .conftest import retry_policy


class _Tools(dict[str, Any]):
    """The registered tools by name, each its ``meta``, answered for as a binding answers."""

    async def get_tool(self, name: str) -> Any:
        if name not in self:
            raise UnknownToolError(name)
        return SimpleNamespace(name=name, meta=self[name])

    declared_turn_timeout = _ResolutionMixin.declared_turn_timeout


@pytest.fixture
def tools() -> _Tools:
    """``plain`` alone, declaring no timeout."""
    return _Tools(plain=None)


def _own(seconds: Any) -> dict[str, Any]:
    return {TOOL_META_TURN_TIMEOUT_SECONDS: seconds}


def _bound_seconds() -> float | None:
    bound = run_bound()
    return None if bound is None else bound.seconds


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


async def test_a_turn_that_does_not_handle_its_cut_fails_naming_the_budget(short_turns: None, tools: _Tools) -> None:
    seen: list[TurnTimeoutError | None] = []

    async def unhandled_turn() -> None:
        async with turn_budget("plain", tools.declared_turn_timeout):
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


async def test_a_turn_that_handles_its_cut_leaves_with_its_own_error(short_turns: None, tools: _Tools) -> None:
    async def handled_turn() -> None:
        async with turn_budget("plain", tools.declared_turn_timeout):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                bound = run_bound()
                assert bound is not None
                assert bound.timed_out() is True
                raise RuntimeError("the turn's own failure") from None

    with pytest.raises(RuntimeError, match="the turn's own failure"):
        await handled_turn()


async def test_a_nested_turn_runs_under_the_outer_window(short_turns: None, tools: _Tools) -> None:
    assert run_bound() is None
    async with turn_budget("plain", tools.declared_turn_timeout):
        outer = run_bound()
        assert outer is not None
        async with turn_budget("plain", tools.declared_turn_timeout):
            assert run_bound() is outer
        assert run_bound() is outer
    assert run_bound() is None


async def test_a_turn_inside_a_run_cut_sooner_never_claims_that_cut(
    turn_timeout: Callable[[str], None], tools: _Tools
) -> None:
    turn_timeout("5")
    own = TimeoutError("the work's own")
    seen: list[TurnTimeoutError | None] = []

    async def turn_in_a_sooner_run() -> None:
        async with bounded_run(0.2) as bound, turn_budget("plain", tools.declared_turn_timeout):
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


async def test_a_body_whose_turn_is_spent_is_not_run_again(short_turns: None, tools: _Tools) -> None:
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
        async with turn_budget("plain", tools.declared_turn_timeout):
            await dispatch_with_retry("fetch", quick, cut_into_a_retryable_error)

    with pytest.raises(ConnectionError, match="the service went away"):
        await turn()

    assert runs == 1


# --- a tool's own timeout ---------------------------------------------------------------


@pytest.mark.parametrize("installation", ["60", None])
@pytest.mark.parametrize("own", [5, 600.0])
async def test_a_tools_own_timeout_stands_over_the_installations(
    turn_timeout: Callable[[str], None], tools: _Tools, installation: str | None, own: float
) -> None:
    if installation is not None:
        turn_timeout(installation)
    tools["own"] = _own(own)
    async with turn_budget("own", tools.declared_turn_timeout):
        assert _bound_seconds() == own


@pytest.mark.parametrize(("installation", "seconds"), [("60", 60.0), (None, None)])
@pytest.mark.parametrize("tool", ["plain", "other meta", "unregistered"])
async def test_a_tool_with_no_timeout_of_its_own_runs_under_the_installations(
    turn_timeout: Callable[[str], None],
    tools: _Tools,
    tool: str,
    installation: str | None,
    seconds: float | None,
) -> None:
    if installation is not None:
        turn_timeout(installation)
    tools["other meta"] = {"tai42/pauses": True}
    async with turn_budget(tool, tools.declared_turn_timeout):
        assert _bound_seconds() == seconds


async def test_a_turn_cut_at_the_tools_own_timeout_names_it(turn_timeout: Callable[[str], None], tools: _Tools) -> None:
    turn_timeout("60")
    tools["own"] = _own(0.1)
    with pytest.raises(TurnTimeoutError, match=r"^turn exceeded the 0\.1s turn timeout$"):
        async with turn_budget("own", tools.declared_turn_timeout):
            await asyncio.sleep(5)


@pytest.mark.parametrize("value", [0, -1, "soon"])
async def test_a_timeout_the_setting_would_refuse_raises_at_the_call(tools: _Tools, value: Any) -> None:
    tools["own"] = _own(value)
    ran = False
    with pytest.raises(ValidationError, match="timeout_seconds"):
        async with turn_budget("own", tools.declared_turn_timeout):
            ran = True
    assert ran is False


async def test_a_nested_call_is_not_cut_at_the_installations_timeout_inside_a_longer_turn(
    turn_timeout: Callable[[str], None], tools: _Tools
) -> None:
    turn_timeout("60")
    tools["own"] = _own(600)
    async with turn_budget("own", tools.declared_turn_timeout), turn_budget("plain", tools.declared_turn_timeout):
        assert _bound_seconds() == 600


async def test_a_nested_call_is_not_cut_at_the_installations_timeout_inside_a_longer_turn_a_sooner_run_cuts(
    turn_timeout: Callable[[str], None], tools: _Tools
) -> None:
    turn_timeout("60")
    tools["own"] = _own(600)
    async with (
        bounded_run(300) as job,
        turn_budget("own", tools.declared_turn_timeout),
        turn_budget("plain", tools.declared_turn_timeout),
    ):
        assert run_bound() is job


async def test_a_nested_call_of_its_own_timeout_is_cut_at_the_sooner_of_the_two(
    turn_timeout: Callable[[str], None], tools: _Tools
) -> None:
    turn_timeout("60")
    tools["short"] = _own(5)
    tools["long"] = _own(600)
    async with turn_budget("plain", tools.declared_turn_timeout):
        async with turn_budget("short", tools.declared_turn_timeout):
            assert _bound_seconds() == 5
        async with turn_budget("long", tools.declared_turn_timeout):
            assert _bound_seconds() == 60
        assert _bound_seconds() == 60


async def test_a_nested_calls_own_cut_leaves_the_turn_around_it_going(
    turn_timeout: Callable[[str], None], tools: _Tools
) -> None:
    turn_timeout("60")
    tools["short"] = _own(0.1)
    async with turn_budget("plain", tools.declared_turn_timeout):
        with pytest.raises(TurnTimeoutError, match=r"^turn exceeded the 0\.1s turn timeout$"):
            async with turn_budget("short", tools.declared_turn_timeout):
                await asyncio.sleep(5)
        bound = run_bound()
        assert bound is not None
        assert bound.timed_out() is False


async def test_a_detached_run_is_unbounded_and_looks_no_tool_up(
    turn_timeout: Callable[[str], None],
) -> None:
    turn_timeout("60")

    async def looked_up(_name: str) -> None:
        raise AssertionError("a detached run asked for its tool's timeout")

    token = mark_detached_run()
    try:
        async with turn_budget("own", looked_up):
            assert run_bound() is None
    finally:
        reset_detached_run(token)
