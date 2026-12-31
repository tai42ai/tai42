"""System-kinds router: the authed door returns every pluggable-kind row inside
the ``{"data": [...]}`` envelope, each validating against ``KindStatus``."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from tai42_skeleton.app.kind_status import KindStatus
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.routers import system_kinds as router

from .._http_requests import http_request
from .._http_responses import response_json


@pytest.fixture
def bound_app(process_app_with_empty_manifest: TaiMCP):
    """The process app singleton bound to ``tai42_app`` with an empty live manifest,
    so the collector reads a started app the way the route does at runtime."""
    return process_app_with_empty_manifest


def _get_request() -> Request:
    return http_request("GET", "/api/system/kinds")


async def test_returns_data_envelope_of_kind_rows(bound_app) -> None:
    resp = await router.list_system_kinds(_get_request())
    assert resp.status_code == 200
    body = response_json(resp)
    assert set(body) == {"data"}
    rows = body["data"]
    assert isinstance(rows, list)
    # Every row round-trips through the model, and the door reports the eleven pluggable
    # kinds plus one row per DB-backed gated feature.
    validated = [KindStatus.model_validate(row) for row in rows]
    assert {row.kind for row in validated} == {
        "identity",
        "accounts",
        "monitoring",
        "storage",
        "files",
        "backend",
        "sandbox",
        "channels",
        "webhook_verifiers",
        "config",
        "studio_plugins",
        "tool_runs",
        "interactions",
        "rate_limit",
        "marketplace_store",
        "tool_meta",
        "connectors",
        "versioning",
        "states",
    }


async def test_the_connectors_row_names_the_key_not_set(bound_app, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "pw")
    monkeypatch.delenv("CONNECTORS_KEK", raising=False)

    resp = await router.list_system_kinds(_get_request())

    row = next(row for row in response_json(resp)["data"] if row["kind"] == "connectors")
    assert row == {
        "kind": "connectors",
        "state": "off",
        "plugin": None,
        "detail": "CONNECTORS_KEK not configured, nothing can be connected, 0 connector(s)",
    }
