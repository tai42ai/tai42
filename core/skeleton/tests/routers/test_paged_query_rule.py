"""The paged doors this table names read the page size from the one ``?page_size=`` query key by one rule.

A door whose operation declares its query publishes every key with its default, hands the operation what the query
carries, and refuses a value its model does not take with a ``422`` naming the key. A door that reads its window by
:func:`~tai42_skeleton.operations.adapter.read_page_window` answers a page size that is not an integer with a ``400``.
Neither names the value.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import pytest

from tai42_skeleton.cli.openapi import build_openapi_spec
from tai42_skeleton.operations import adapter
from tai42_skeleton.operations import hooks as hook_ops
from tai42_skeleton.operations import states as state_ops
from tai42_skeleton.operations import states_outbox as outbox_ops
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers import hooks, states

from .._http_requests import http_request
from .._http_responses import response_json
from ._json_body_stand_in import json_body_stand_in

_RECORD = "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"
_SUBJECT = {"target_kind": "agent", "target_name": "a", "kind": "thread", "key": "t"}

# Each declared door: its route's handler and path params, its published path, the module its operation reads its page
# bound from, and the keys it publishes with their defaults.
_DECLARED: dict[str, tuple[Any, dict[str, str], str, Any, dict[str, Any]]] = {
    "subjects": (
        states.list_state_subjects,
        {"name": "alerts"},
        "/api/states/{name}/subjects",
        state_ops,
        {"kind": None, "page_size": 200, "cursor": None},
    ),
    "check": (
        states.check_state_records,
        {"name": "alerts"},
        "/api/states/{name}/records/check",
        state_ops,
        {"kind": None, "page_size": 200, "cursor": None},
    ),
    "writes": (
        states.list_state_writes,
        {"name": "alerts", **_SUBJECT},
        f"{_RECORD}/writes",
        state_ops,
        {"page_size": 200, "cursor": None},
    ),
    "pending saves": (
        states.list_state_pending_saves,
        {},
        "/api/state-pending-saves",
        outbox_ops,
        {"status": None, "page_size": 50, "cursor": None},
    ),
    "hook runs": (
        hooks.list_hook_runs,
        {},
        "/api/hook-runs",
        hook_ops,
        {"status": None, "page_size": 50, "cursor": None},
    ),
}
_DOORS = pytest.mark.parametrize("door", _DECLARED.values(), ids=_DECLARED.keys())
_WITH_STATUS = pytest.mark.parametrize("door", [_DECLARED["pending saves"], _DECLARED["hook runs"]])


@lru_cache(maxsize=1)
def _spec() -> dict[str, Any]:
    return build_openapi_spec()


def _published(path: str, method: str) -> dict[str, dict[str, Any]]:
    parameters = _spec()["paths"][path][method]["parameters"]
    return {parameter["name"]: parameter for parameter in parameters if parameter["in"] == "query"}


async def _asked(door, query: str) -> Any:
    handler, path_params, path, _module, _defaults = door
    return await handler(http_request("GET", path, query=query, path_params=path_params))


class _PageSizeRead(Exception):  # noqa: N818 - a stop the test raises where the size is read, no error
    """A page size was read: the read stops there."""


@pytest.fixture
def page_sizes(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The page sizes the declared doors' operations were handed; each read stops there."""
    asked: list[object] = []

    def page_limit(page_size: object, *, max_page_size: int) -> int:
        asked.append(page_size)
        raise _PageSizeRead

    for module in (state_ops, outbox_ops, hook_ops):
        monkeypatch.setattr(module, "page_limit", page_limit)
    return asked


@_DOORS
def test_a_declared_door_publishes_each_query_key_with_its_default(door) -> None:
    _handler, _path_params, path, _module, defaults = door
    published = _published(path, "get")
    assert {name: parameter["schema"].get("default") for name, parameter in published.items()} == defaults
    assert all(parameter["description"] and not parameter["required"] for parameter in published.values())


@_DOORS
@pytest.mark.parametrize("page_size", [7, None])
async def test_a_declared_door_hands_the_operation_its_page_size_or_the_published_default(
    page_sizes: list[object], door, page_size: int | None
) -> None:
    with pytest.raises(_PageSizeRead):
        await _asked(door, "" if page_size is None else f"page_size={page_size}")
    assert page_sizes == [door[4]["page_size"] if page_size is None else page_size]


@_DOORS
async def test_a_page_size_a_declared_door_cannot_read_is_a_422_naming_the_key(page_sizes: list[object], door) -> None:
    answer = await _asked(door, "page_size=many")
    assert answer.status_code == 422
    assert response_json(answer) == {
        "error": "invalid query parameters",
        "fields": [{"loc": ["page_size"], "type": "int_parsing"}],
    }
    assert page_sizes == []


@_WITH_STATUS
async def test_a_status_a_listing_does_not_know_is_a_422_naming_the_key(page_sizes: list[object], door) -> None:
    answer = await _asked(door, "status=held")
    assert answer.status_code == 422
    assert response_json(answer) == {
        "error": "invalid query parameters",
        "fields": [{"loc": ["status"], "type": "literal_error"}],
    }
    assert page_sizes == []


def test_the_template_upload_publishes_its_replace_key() -> None:
    published = _published("/api/state-templates/{name}", "put")
    assert set(published) == {"replace"}
    assert published["replace"]["schema"]["default"] is False
    assert published["replace"]["description"]


async def test_a_page_window_carries_the_page_size_the_query_names() -> None:
    window = await adapter.read_page_window(json_body_stand_in(query_params={"page_size": "7"}))
    assert window == {"cursor": None, "page_size": 7}


async def test_a_page_window_with_no_page_size_leaves_the_operation_its_default() -> None:
    assert await adapter.read_page_window(json_body_stand_in(query_params={})) == {"cursor": None}


async def test_a_page_window_whose_page_size_is_not_an_integer_is_refused_naming_the_key() -> None:
    with pytest.raises(BadRequestError, match=r"^'page_size' must be an integer$"):
        await adapter.read_page_window(json_body_stand_in(query_params={"page_size": "many"}))


@pytest.mark.parametrize(("query", "value"), [({}, None), ({"n": "-3"}, -3), ({"n": "12"}, 12)])
def test_a_query_integer_is_the_integer_its_key_names_or_none_when_absent(query: dict[str, str], value) -> None:
    assert adapter.read_query_int(json_body_stand_in(query_params=query), "n") == value
