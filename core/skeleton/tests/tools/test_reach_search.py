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


_SESSIONS = [
    BridgeTool(name="archive_notes", description="Stores a note to a file, a day at a time."),
    BridgeTool(name="list_sessions", description="Lists the sessions a caller may read, a page at a time."),
    BridgeTool(name="start_session", description="Start a session."),
    BridgeTool(name="stop_session", description="Stop a running session."),
    BridgeTool(name="stop-all", description="Ends every one."),
]


def test_a_phrase_finds_first_the_tool_that_matches_most_of_its_words() -> None:
    found = [entry.name for entry in rank_reach(_SESSIONS, "stop a session", 10)]

    assert found == ["stop_session", "start_session", "archive_notes", "list_sessions", "stop-all"]


def test_a_whole_name_finds_its_tool_alone() -> None:
    assert [entry.name for entry in rank_reach(_SESSIONS, "stop_session", 10)] == ["stop_session"]


def test_letters_inside_another_word_are_no_match() -> None:
    assert rank_reach(_SESSIONS, "to sess art", 10) == [_SESSIONS[0]]


def test_a_word_said_twice_counts_once() -> None:
    reach = [
        BridgeTool(name="one", description="notes notes notes"),
        BridgeTool(name="two", description="reads notes"),
    ]

    assert [entry.name for entry in rank_reach(reach, "notes notes reads", 10)] == ["two", "one"]
