"""The paged doors this table names read the page size from the one ``?page_size=`` query key by the one integer rule.

A key the query carries reaches the operation as an integer; an absent one leaves the operation its own
default; a value that is not an integer is a ``400`` naming the key, never the value.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from starlette.requests import Request

from tai42_skeleton.operations import adapter
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers import hooks, runs, states
from tai42_skeleton.routers.conversations import extractors

from ._json_body_stand_in import json_body_stand_in

_PAGED_EXTRACTORS: dict[str, tuple[Callable[[Request], Awaitable[dict[str, Any]]], dict[str, str]]] = {
    "runs._extract_runs_query": (runs._extract_runs_query, {}),
    "conversations._extract_paging": (extractors._extract_paging, {}),
    "conversations._extract_transcript_query": (extractors._extract_transcript_query, {"thread_id": "t-1"}),
    "conversations._extract_message_search_query": (extractors._extract_message_search_query, {"q": "widget"}),
    "hooks._extract_hook_runs_query": (hooks._extract_hook_runs_query, {}),
    "states._extract_subjects_query": (states._extract_subjects_query, {}),
    "states._extract_pending_saves_query": (states._extract_pending_saves_query, {}),
    "adapter.read_page_window": (adapter.read_page_window, {}),
}
_DOORS = pytest.mark.parametrize(("extract", "query"), _PAGED_EXTRACTORS.values(), ids=_PAGED_EXTRACTORS.keys())


@_DOORS
async def test_a_paged_door_hands_the_operation_the_page_size_its_query_names(extract, query) -> None:
    context = await extract(json_body_stand_in(query_params={**query, "page_size": "7"}))
    assert context["page_size"] == 7


@_DOORS
async def test_a_paged_door_with_no_page_size_leaves_the_operation_its_default(extract, query) -> None:
    context = await extract(json_body_stand_in(query_params=query))
    assert "page_size" not in context


@_DOORS
async def test_a_page_size_that_is_not_an_integer_is_refused_naming_the_key(extract, query) -> None:
    with pytest.raises(BadRequestError, match=r"^'page_size' must be an integer$"):
        await extract(json_body_stand_in(query_params={**query, "page_size": "many"}))


@pytest.mark.parametrize(("query", "value"), [({}, None), ({"n": "-3"}, -3), ({"n": "12"}, 12)])
def test_a_query_integer_is_the_integer_its_key_names_or_none_when_absent(query: dict[str, str], value) -> None:
    assert adapter.read_query_int(json_body_stand_in(query_params=query), "n") == value
