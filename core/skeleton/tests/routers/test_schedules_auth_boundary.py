"""The schedules router's auth boundary, pinned with access control ENABLED.

Every ``/api/schedules*`` door is AUTHED — list/create/delete drive the
scheduling backend's tools and ``server-datetime`` reads the server clock. A
small ASGI app mounts the routes behind the real ``AuthAdapter`` stack; the
verifier's tier-1 mapping is seeded via ``AccessControlSettings(path_patterns=...)``
and tier 2 as a route-table row pointing at a protected resource. The pin
asserts that a call with NO credential is rejected on every route.
"""

from __future__ import annotations

import pytest
from starlette.routing import Route

from tai42_skeleton.routers import schedules as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [
    Route("/api/schedules", router.list_schedules, methods=["GET"]),
    Route("/api/schedules", router.create_schedule, methods=["POST"]),
    Route("/api/schedules/server-datetime", router.server_datetime, methods=["GET"]),
    Route("/api/schedules/{schedule_name}", router.delete_schedule, methods=["DELETE"]),
]
_STANCES = {
    r"/api/schedules": AUTHED,
    r"/api/schedules/server-datetime": AUTHED,
    r"/api/schedules/[^/]+": AUTHED,
}


@pytest.fixture
def guarded_client(monkeypatch):
    return boundary_client(monkeypatch, _ROUTES, _STANCES)


def test_list_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/schedules").status_code in (401, 403)


def test_create_rejected_without_auth(guarded_client):
    resp = guarded_client.post("/api/schedules", json={"target_kind": "tool", "target_name": "send_report"})
    assert resp.status_code in (401, 403)


def test_server_datetime_rejected_without_auth(guarded_client):
    assert guarded_client.get("/api/schedules/server-datetime").status_code in (401, 403)


def test_delete_rejected_without_auth(guarded_client):
    assert guarded_client.delete("/api/schedules/nightly").status_code in (401, 403)
