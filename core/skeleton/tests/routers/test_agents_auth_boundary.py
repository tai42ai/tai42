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

_ROUTES = [Route("/api/agents", router.list_agents, methods=["GET"])]
_STANCES = {r"/api/agents": AUTHED}


@pytest.fixture
def guarded_client(monkeypatch):
    return boundary_client(monkeypatch, _ROUTES, _STANCES)


def test_list_rejected_without_auth(guarded_client):
    resp = guarded_client.get("/api/agents")
    assert resp.status_code in (401, 403)
