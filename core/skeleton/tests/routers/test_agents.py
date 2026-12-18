"""Agents router tests — the ``/api/agents`` list door and the ``/api/agent-defaults`` and ``/api/skills`` reads.

Handlers are driven directly (the router-test pattern).
"""

from __future__ import annotations

import asyncio

from starlette.requests import Request
from starlette.responses import Response

from tai42_skeleton.app import instance
from tai42_skeleton.cli.openapi import build_openapi_spec
from tai42_skeleton.manifest import Manifest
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


def test_the_skills_read_answers_at_its_sibling_path_on_the_agents_door() -> None:
    get = build_openapi_spec()["paths"]["/api/skills"]["get"]
    assert get["operationId"] == "get_api_skills"
    skill = {"name": "writing-guide", "version": "1.2.0", "description": "House writing style."}

    async def read() -> Response:
        async with instance.app.app_context(Manifest.model_validate({"skills": [skill]})):
            return await router.list_skills(http_request("GET", "/api/skills", client=("1.2.3.4", 1)))

    resp = asyncio.run(read())
    assert resp.status_code == 200, response_json(resp)
    assert response_json(resp) == {"data": [skill]}
