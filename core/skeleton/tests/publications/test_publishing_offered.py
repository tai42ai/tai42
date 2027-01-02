"""While publishing is off every route and every tool of the publications refuses; once it is on they answer."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from starlette.requests import Request
from starlette.responses import Response
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.errors import NotSupportedError
from tai42_skeleton.operations.projection import _make_tool
from tai42_skeleton.operations.publications.publishing import PublishingView
from tai42_skeleton.operations.registry import OperationMetadata, operation_registry
from tai42_skeleton.publications.publishing_read import PUBLISHING_NOT_CONFIGURED_CODE, require_publishing
from tai42_skeleton.routers import publications as router

from .._deployment_settings import set_public_base_url, turn_default_database_on
from .._http_requests import http_request, json_request
from .._http_responses import response_data, response_json

#: Each operation's arguments, ``name`` among them where it names a publication.
_ARGUMENTS: dict[str, dict[str, Any]] = {
    "create_publication": {"name": "notes", "kind": "files"},
    "delete_publication": {"name": "notes"},
    "get_publication": {"name": "notes"},
    "get_publication_app": {"name": "notes"},
    "get_publication_version": {"name": "notes", "version": 1},
    "get_publishing": {},
    "go_live": {"name": "notes", "version": 1},
    "list_publication_versions": {"name": "notes"},
    "list_publications": {},
    "publish_version": {"name": "notes", "stored": "a.txt"},
    "rename_publication": {"name": "notes", "new_name": "other"},
    "save_publication_settings": {"name": "notes", "domain": None},
    "share_publication": {"name": "notes", "share_with": ["bob"]},
    "unshare_publication": {"name": "notes"},
}


@pytest.fixture(autouse=True)
def publishing_off(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_default_database_on(monkeypatch)
    set_public_base_url(monkeypatch, None)


def _operations() -> dict[str, OperationMetadata]:
    return {op.name: op for op in operation_registry.all_staged() if "publications" in op.tags}


def _request(operation: str) -> Request:
    """The request ``operation``'s route takes: what its path does not name stands in the body."""
    arguments = _ARGUMENTS[operation]
    if operation == "create_publication":
        return json_request("POST", "/api/publications", body=arguments)
    body = {key: value for key, value in arguments.items() if key != "name"}
    path = {"name": "notes"} | ({"version": "1"} if operation == "get_publication_version" else {})
    return json_request("POST", "/api/publications/notes", body=body, after_body="body", **path)


def test_every_operation_of_the_family_has_its_case_and_its_handler() -> None:
    assert set(_operations()) == set(_ARGUMENTS)
    assert set(router.__all__) == {*_ARGUMENTS, "tls_ask"}


def _refusal() -> str:
    with pytest.raises(NotSupportedError, match="TAI_PUBLIC_BASE_URL") as refused:
        require_publishing()
    return str(refused.value)


@pytest.mark.parametrize("operation", sorted(_ARGUMENTS))
async def test_a_route_answers_the_named_501(operation: str) -> None:
    handler: Callable[[Request], Awaitable[Response]] = getattr(router, operation)
    answer = await handler(_request(operation))
    assert answer.status_code == 501
    assert response_json(answer) == {"error": _refusal(), "code": PUBLISHING_NOT_CONFIGURED_CODE}


@pytest.mark.parametrize("operation", sorted(_ARGUMENTS))
async def test_a_tool_raises_the_same_words(operation: str) -> None:
    with pytest.raises(ToolError, match=f"^{re.escape(_refusal())}$"):
        await _make_tool(_operations()[operation])(**_ARGUMENTS[operation])


async def test_a_base_url_set_later_offers_the_family_with_no_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await router.get_publishing(http_request(path="/api/publishing"))).status_code == 501
    monkeypatch.setenv("TAI_PUBLIC_BASE_URL", "https://platform.example")
    reset_all_settings()
    answer = await router.get_publishing(http_request(path="/api/publishing"))
    assert response_data(answer)["domain"] == "platform.example"
    told = await _make_tool(_operations()["get_publishing"])()
    assert isinstance(told, PublishingView)
    assert told.domain == "platform.example"
