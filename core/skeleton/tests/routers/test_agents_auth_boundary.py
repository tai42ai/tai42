"""The agents auth boundary, pinned with access control ENABLED.

A small ASGI app mounts the agents routes behind the real three-middleware stack
(Authentication -> AuthContext -> ResourceGuard). Every route is protected (no
public door on this surface), so an unauthenticated request to any is rejected
before it reaches the handler.
"""

from __future__ import annotations

import pytest
from starlette.routing import Route

from tai42_skeleton.routers import agents as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [
    Route("/api/agents", router.list_agents, methods=["GET"]),
    Route("/api/agents/spec-runnable", router.list_spec_runnable_agents, methods=["GET"]),
    Route("/api/agents/{name}/runs", router.run_agent, methods=["POST"]),
    Route("/api/agents/authored/{name}/runs", router.run_authored_agent, methods=["POST"]),
]
_STANCES = {
    r"/api/agents": AUTHED,
    r"/api/agents/spec-runnable": AUTHED,
    r"/api/agents/[^/]+/runs": AUTHED,
    r"/api/agents/authored/[^/]+/runs": AUTHED,
}


@pytest.fixture
def guarded_client(monkeypatch):
    return boundary_client(monkeypatch, _ROUTES, _STANCES)


def test_list_rejected_without_auth(guarded_client):
    resp = guarded_client.get("/api/agents")
    assert resp.status_code in (401, 403)


def test_spec_runnable_list_rejected_without_auth(guarded_client):
    resp = guarded_client.get("/api/agents/spec-runnable")
    assert resp.status_code in (401, 403)


def test_run_rejected_without_auth(guarded_client):
    resp = guarded_client.post("/api/agents/faker/runs", json={"prompt": "hi"})
    assert resp.status_code in (401, 403)


def test_authored_run_rejected_without_auth(guarded_client):
    resp = guarded_client.post("/api/agents/authored/faker/runs", json={"user_message": "hi"})
    assert resp.status_code in (401, 403)
