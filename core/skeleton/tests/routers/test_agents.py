"""Agents router tests — the ``/api/agents`` list door and the ``/api/agent-defaults`` read.

Handlers are driven directly (the router-test pattern).
"""

from __future__ import annotations

from starlette.requests import Request

from tai42_skeleton.cli.openapi import build_openapi_spec
from tai42_skeleton.operations.sessions import template_reads
from tai42_skeleton.routers import agents as router

from .._http_requests import http_request
from .._http_responses import response_data, response_json


def _make_get_request() -> Request:
    return http_request("GET", "/api/agents", client=("1.2.3.4", 1))


async def test_the_list_route_answers_the_one_list_in_the_data_envelope(monkeypatch):
    monkeypatch.setattr(template_reads, "component_store_configured", lambda _component: False)
    resp = await router.list_agents(_make_get_request())
    assert resp.status_code == 200
    assert response_json(resp) == {"data": {"items": [], "total": 0}}


async def test_the_defaults_read_answers_at_its_sibling_path_on_the_agents_door() -> None:
    get = build_openapi_spec()["paths"]["/api/agent-defaults"]["get"]
    assert get["operationId"] == "get_api_agent_defaults"
    resp = await router.get_agent_defaults(_make_get_request())
    assert resp.status_code == 200
    assert set(response_data(resp)) == {"tools", "instructions"}
