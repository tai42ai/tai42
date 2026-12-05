"""The channels router's auth boundary, pinned with access control ENABLED.

``GET /api/channels`` enumerates the deployment's installed delivery channels —
deployment-topology information, so it is AUTHED. This asserts the catalog read
is rejected with no credential — the handler never runs.
"""

from __future__ import annotations

from starlette.routing import Route

import tai42_skeleton.routers.channels as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [Route("/api/channels", router.list_channels, methods=["GET"])]
_STANCES = {r"/api/channels": AUTHED}


def test_list_channels_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    resp = client.get("/api/channels")
    assert resp.status_code in (401, 403)
