"""The doors this table names read an integer from their JSON body by the one rule.

An optional key the body carries reaches the operation as the integer; an absent or ``null`` one leaves
the operation its own default; a value that is not an integer, ``true`` and ``false`` among them, is a
``400`` naming the key, never the value. A required key that is missing is the same refusal's own text.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from starlette.requests import Request

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.routers import api_keys, config, presets, states

from ._json_body_stand_in import json_body_stand_in

_Extractor = Callable[[Request], Awaitable[dict[str, Any]]]

_OPTIONAL: dict[str, tuple[_Extractor, str, dict[str, Any]]] = {
    "states._extract_search": (states._extract_search, "page_size", {"filters": {}}),
    "api_keys._extract_create_claim_link": (api_keys._extract_create_claim_link, "ttl_seconds", {"api_key": "sk-x"}),
}
_REQUIRED: dict[str, _Extractor] = {
    "api_keys._extract_rollback_policy": api_keys._extract_rollback_policy,
    "config._extract_profile_rollback": config._extract_profile_rollback,
    "presets._extract_rollback": presets._extract_rollback,
}
_NOT_INTEGERS = pytest.mark.parametrize("value", [True, False, "7", 7.5, [7]])
_OPTIONAL_DOORS = pytest.mark.parametrize(("extract", "key", "body"), _OPTIONAL.values(), ids=_OPTIONAL.keys())
_REQUIRED_DOORS = pytest.mark.parametrize("extract", _REQUIRED.values(), ids=_REQUIRED.keys())


@_OPTIONAL_DOORS
async def test_an_optional_body_integer_reaches_the_operation_as_given(extract, key: str, body: dict) -> None:
    context = await extract(json_body_stand_in({**body, key: 7}))
    assert context[key] == 7


@_OPTIONAL_DOORS
@pytest.mark.parametrize("sent_as_null", [False, True], ids=["missing", "null"])
async def test_an_absent_optional_body_integer_is_none_or_left_out(
    extract, key: str, body: dict, sent_as_null: bool
) -> None:
    context = await extract(json_body_stand_in({**body, key: None} if sent_as_null else body))
    assert context.get(key) is None


@_OPTIONAL_DOORS
@_NOT_INTEGERS
async def test_an_optional_body_value_that_is_not_an_integer_is_refused_naming_the_key(
    extract, key: str, body: dict, value: object
) -> None:
    with pytest.raises(BadRequestError, match=rf"^'{key}' must be an integer$"):
        await extract(json_body_stand_in({**body, key: value}))


@_REQUIRED_DOORS
async def test_a_required_body_integer_reaches_the_operation_as_given(extract) -> None:
    assert await extract(json_body_stand_in({"version": 3})) == {"version": 3}


@_REQUIRED_DOORS
@pytest.mark.parametrize("value", [None, True, False, "3", 3.5])
async def test_a_required_body_integer_missing_or_not_an_integer_is_refused_naming_the_key(extract, value) -> None:
    sent = {} if value is None else {"version": value}
    with pytest.raises(BadRequestError, match=r"^body must contain an integer 'version'$"):
        await extract(json_body_stand_in(sent))
