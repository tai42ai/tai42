"""The notifications router's auth boundary, pinned with access control ENABLED.

``GET /api/notifications`` returns the deployment's internal notifications, so it
is AUTHED. This asserts the inbox read is rejected with no credential — the
handler never runs.
"""

from __future__ import annotations

from starlette.routing import Route

import tai42_skeleton.routers.notifications as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [Route("/api/notifications", router.list_notifications, methods=["GET"])]
_STANCES = {r"/api/notifications": AUTHED}


def test_list_notifications_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    resp = client.get("/api/notifications")
    assert resp.status_code in (401, 403)
