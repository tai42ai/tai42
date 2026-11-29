"""Every owned kind's create and edit body refuses a field the platform writes as an unknown field."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from starlette.requests import Request
from tai42_contract.app import tai42_app

from tai42_skeleton.app.instance import app as skeleton_app
from tai42_skeleton.operations import BadRequestError

with tai42_app.bound(skeleton_app):
    from tai42_skeleton.routers import hooks, presets, schedules, storage
    from tai42_skeleton.routers.conversations import extractors as conversation_extractors

#: The ownership fields the platform writes, and the fingerprint it derives: never a request body's.
_PLATFORM_FIELDS = ("owner", "visibility", "shared_with", "enabled", "transferred_by", "transferred_at")
_DERIVED_FIELDS = ("runs_as_fingerprint",)

_Extractor = Callable[[Request], Awaitable[dict[str, Any]]]

# Each door: its extractor, a body it accepts, the refusal's ``invalid <what>`` and the fields refused.
_DOORS: list[tuple[str, _Extractor, dict[str, Any], str, tuple[str, ...]]] = [
    (
        "hook",
        hooks._extract_hook_params,
        {"name": "h", "topic": "t", "tool": "forward"},
        "hook params",
        _PLATFORM_FIELDS + _DERIVED_FIELDS,
    ),
    (
        "trigger-link",
        hooks._extract_trigger_link_params,
        {"topic": "t", "ttl_seconds": None},
        "trigger link params",
        _PLATFORM_FIELDS + _DERIVED_FIELDS,
    ),
    (
        "schedule",
        schedules._extract_create,
        {"tool_name": "send_report"},
        "schedule create params",
        _PLATFORM_FIELDS + _DERIVED_FIELDS,
    ),
    (
        "route",
        conversation_extractors._extract_route_create,
        {
            "door": "api:conversations-messages",
            "target_kind": "agent",
            "target_name": "relay",
            "runs_as": "svc",
        },
        "conversation route",
        _PLATFORM_FIELDS + _DERIVED_FIELDS,
    ),
    (
        "preset-create",
        presets._extract_create,
        {"name": "p", "base_tool": "weather", "description": "d"},
        "preset create",
        _PLATFORM_FIELDS,
    ),
    ("preset-version", presets._extract_save_version, {"description": "d"}, "preset version", _PLATFORM_FIELDS),
    ("file", storage._extract_upload, {"id": "a.txt", "content_text": "x"}, "storage upload", _PLATFORM_FIELDS),
]


def _request(body: dict[str, Any]) -> Request:
    payload = json.dumps(body).encode()
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "headers": [],
        "path_params": {"route_name": "chat", "name": "p"},
        "query_string": b"",
    }
    return Request(scope, receive)


@pytest.mark.parametrize(("extract", "body"), [(door[1], door[2]) for door in _DOORS], ids=[d[0] for d in _DOORS])
async def test_the_body_without_a_platform_field_is_accepted(extract: _Extractor, body: dict[str, Any]) -> None:
    await extract(_request(body))


@pytest.mark.parametrize(
    ("extract", "body", "what", "field"),
    [(door[1], door[2], door[3], field) for door in _DOORS for field in door[4]],
    ids=[f"{door[0]}-{field}" for door in _DOORS for field in door[4]],
)
async def test_a_body_naming_a_platform_field_is_refused_as_an_unknown_field(
    extract: _Extractor, body: dict[str, Any], what: str, field: str
) -> None:
    with pytest.raises(BadRequestError, match=rf"^invalid {what}: Extra inputs are not permitted$"):
        await extract(_request({**body, field: "bob"}))
