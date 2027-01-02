"""The sessions list route reads its ``?state=&agent=`` filters through the operation's query model."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import tai42_skeleton.routers.sessions as router
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.sessions import session_acts


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    async def list_records(*_args: Any, **kwargs: Any) -> list[Any]:
        asked.append(kwargs)
        return []

    monkeypatch.setattr(session_acts, "list_records", list_records)
    monkeypatch.setattr(session_acts, "caller", lambda: "p-1")
    monkeypatch.setattr(session_acts, "restricted_identity", lambda: None)
    return asked


def _client() -> TestClient:
    path = operation_metadata_of(session_acts.list_sessions).route_template or ""
    return TestClient(Starlette(routes=[Route(path, router.list_sessions, methods=["GET"])]))


def test_the_list_route_hands_its_filters_to_the_operation(listed: list[dict[str, Any]]) -> None:
    answer = _client().get("/api/sessions", params={"agent": "a-1", "state": "idle"})

    assert answer.status_code == 200, answer.text
    assert listed == [{"key": None, "state": "idle", "agent": "a-1"}]


@pytest.mark.parametrize("query", ["state=sleeping", "colour=red", "agent=a-1&agent=a-2"])
def test_a_filter_the_query_model_refuses_is_a_422(listed: list[dict[str, Any]], query: str) -> None:
    answer = _client().get(f"/api/sessions?{query}")

    assert answer.status_code == 422, answer.text
    assert answer.json()["error"] == "invalid query parameters"
    assert listed == []
