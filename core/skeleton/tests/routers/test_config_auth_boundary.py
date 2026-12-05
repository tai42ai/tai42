"""The config router's auth boundary, pinned with access control ENABLED.

The ``/api/config/*`` doors read and mutate deployment config (env values,
secret marks, the settings-schema surface with resolved secret values), so they
are all AUTHED. This asserts the settings-schema read is rejected with no
credential — the handler never runs, so its config deps are irrelevant.
"""

from __future__ import annotations

from starlette.routing import Route

import tai42_skeleton.routers.config as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [
    Route("/api/config/settings-schema", router.read_settings_schema, methods=["GET"]),
    Route("/api/config/env", router.read_env, methods=["GET"]),
]
_STANCES = {
    r"/api/config/settings-schema": AUTHED,
    r"/api/config/env": AUTHED,
}


def test_settings_schema_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/config/settings-schema").status_code in (401, 403)


def test_env_read_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/config/env").status_code in (401, 403)
