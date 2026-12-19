"""The one ranking of a tool search: best match first, as many as asked, else as many as the setting names."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.agent_kinds import BridgeTool

from tai42_skeleton.settings.tool_search import tool_search_settings
from tai42_skeleton.tools.reach_search import rank_reach

_REACH = [
    BridgeTool(name="alpha", description="reads notes"),
    BridgeTool(name="beta", description="writes notes, lists notes"),
    BridgeTool(name="clock", description="tells the time"),
    BridgeTool(name="gamma", description="deletes notes"),
]


@pytest.fixture
def bound_of_two(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TAI_TOOLS_SEARCH_MAX_RESULTS", "2")
    tool_search_settings.cache_clear()
    yield
    tool_search_settings.cache_clear()


@pytest.mark.parametrize(
    ("max_results", "found"), [(None, ["beta", "alpha"]), (1, ["beta"]), (3, ["beta", "alpha", "gamma"])]
)
def test_a_search_answers_as_many_as_it_asks_else_as_many_as_the_setting_names(
    bound_of_two: None, max_results: int | None, found: list[str]
) -> None:
    assert [entry.name for entry in rank_reach(_REACH, "notes", max_results)] == found
