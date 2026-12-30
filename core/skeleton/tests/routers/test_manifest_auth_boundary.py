"""The manifest router's auth boundary, pinned with access control ENABLED.

Every ``/api/manifest`` / ``/api/mcp-*`` door reads or mutates the live manifest
and MCP config (which can embed connector tokens in MCP client config), so all
are AUTHED. Each asserts an unauthenticated request is denied before the handler
runs.
"""

from __future__ import annotations

from starlette.routing import Route

import tai42_skeleton.routers.manifest as router

from ._auth_boundary import AUTHED, boundary_client

_ROUTES = [
    Route("/api/manifest", router.get_manifest, methods=["GET"]),
    Route("/api/manifest/preserved", router.get_manifest_preserved, methods=["GET"]),
    Route("/api/mcp-config", router.set_mcp_config, methods=["POST"]),
    Route("/api/mcp-config/secret-env", router.set_mcp_secret_env, methods=["POST"]),
    Route("/api/mcp-config/schema", router.get_mcp_config_schema, methods=["GET"]),
    Route("/api/mcp-status", router.get_mcp_status, methods=["GET"]),
    Route("/api/mcp-status/{title}/reload", router.reload_mcp, methods=["POST"]),
    Route("/api/mcp-status/{title}/advertised-tools", router.list_mcp_advertised_tools, methods=["GET"]),
    Route("/api/mcp-config/entries/{title}/tool-filter", router.set_mcp_tool_filter, methods=["PUT"]),
    Route("/api/mcp-config/entries/{title}/settings", router.set_mcp_server_settings, methods=["PUT"]),
]
_STANCES = {
    r"/api/manifest": AUTHED,
    r"/api/manifest/preserved": AUTHED,
    r"/api/mcp-config": AUTHED,
    r"/api/mcp-config/secret-env": AUTHED,
    r"/api/mcp-config/schema": AUTHED,
    r"/api/mcp-status": AUTHED,
    r"/api/mcp-status/[^/]+/reload": AUTHED,
    r"/api/mcp-status/[^/]+/advertised-tools": AUTHED,
    r"/api/mcp-config/entries/[^/]+/tool-filter": AUTHED,
    r"/api/mcp-config/entries/[^/]+/settings": AUTHED,
}


def test_get_manifest_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/manifest").status_code in (401, 403)


def test_get_manifest_preserved_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/manifest/preserved").status_code in (401, 403)


def test_set_mcp_config_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.post("/api/mcp-config", json={}).status_code in (401, 403)


def test_set_mcp_secret_env_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.post("/api/mcp-config/secret-env", json={}).status_code in (401, 403)


def test_mcp_config_schema_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/mcp-config/schema").status_code in (401, 403)


def test_mcp_status_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/mcp-status").status_code in (401, 403)


def test_reload_mcp_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.post("/api/mcp-status/some_title/reload").status_code in (401, 403)


def test_list_mcp_advertised_tools_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.get("/api/mcp-status/some_title/advertised-tools").status_code in (401, 403)


def test_set_mcp_tool_filter_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.put("/api/mcp-config/entries/some_title/tool-filter", json={}).status_code in (401, 403)


def test_set_mcp_server_settings_rejected_without_auth(monkeypatch):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.put("/api/mcp-config/entries/some_title/settings", json={}).status_code in (401, 403)
