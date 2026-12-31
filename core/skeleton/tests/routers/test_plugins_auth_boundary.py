"""The Studio-plugin auth boundary, pinned with access control ENABLED.

SPA + plugin-bundle assets are PUBLIC (the login screen must load before any
credential exists); the registry listing and every data route stay AUTHED. The
prefix-collision pin asserts that even a BROAD public SPA matcher that also
matches ``/api/plugins`` does NOT un-auth the registry listing — deny wins.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.routing import Route
from tai42_kit.registry import StagedSlot

import tai42_skeleton.plugins.registry as reg
import tai42_skeleton.routers.plugins as router
from tai42_skeleton.plugins.registry import build_registry, set_current_registry
from tai42_skeleton.routers.well_known import protected_resource_metadata

from ._auth_boundary import AUTHED, PUBLIC, boundary_client

_ROUTES = [
    Route("/api/plugins", router.list_studio_plugins, methods=["GET"]),
    Route("/api/plugins/{name}/studio/{path:path}", router.serve_studio_asset, methods=["GET"]),
    Route("/{spa_path:path}", router.serve_spa, methods=["GET"]),
]
# The SPA matcher is deliberately BROAD (``/.*``) — it also matches ``/api/plugins``, so
# this doubles as the prefix-collision pin.
_STANCES = {
    r"/api/plugins": AUTHED,
    r"/api/plugins/[^/]+/studio/.+": PUBLIC,
    r"/.*": PUBLIC,
}


def _build_env(tmp_path: Path) -> tuple[Path, Path]:
    plugin_studio = tmp_path / "plugin" / "studio"
    plugin_studio.mkdir(parents=True)
    (plugin_studio / "index-a1b2c3.js").write_text("export const x=1;\n", encoding="utf-8")
    digest = reg._hash_file(plugin_studio / "index-a1b2c3.js")
    (plugin_studio / "studio-manifest.json").write_text(
        json.dumps(
            {
                "name": "acme_plugin",
                "version": "0.1.0",
                "api_version": 1,
                "entry": "index-a1b2c3.js",
                "integrity": {"index-a1b2c3.js": digest},
                "contributions": {},
            }
        ),
        encoding="utf-8",
    )
    dist = tmp_path / "dist"
    (dist / "vendor").mkdir(parents=True)
    for rel in reg.VENDOR_MODULES.values():
        (dist / rel).write_text("export {};\n", encoding="utf-8")
    (dist / "index.html").write_text("<head><!--tai-importmap--></head>", encoding="utf-8")
    return plugin_studio, dist


@pytest.fixture
def guarded_client(tmp_path, monkeypatch):
    plugin_studio, dist = _build_env(tmp_path)
    monkeypatch.setattr(reg, "_studio_root", lambda package: plugin_studio)
    monkeypatch.setattr(reg, "_REGISTRY", StagedSlot())
    set_current_registry(build_registry(["acme_plugin"], str(dist)))
    monkeypatch.setattr(router, "plugins_settings", lambda: type("S", (), {"studio_dist_path": str(dist)})())
    return boundary_client(monkeypatch, _ROUTES, _STANCES)


def test_asset_reachable_unauthenticated(guarded_client):
    resp = guarded_client.get("/api/plugins/acme_plugin/studio/index-a1b2c3.js")
    assert resp.status_code == 200  # handler reached = public


def test_spa_reachable_unauthenticated(guarded_client):
    resp = guarded_client.get("/tools")
    assert resp.status_code == 200  # index.html fallback, public


def test_broad_public_matcher_does_not_unauth_registry(guarded_client):
    # Even though the ``/.*`` public matcher also matches ``/api/plugins``, the
    # protected mapping wins (deny-wins accumulation) — the listing stays authed.
    resp = guarded_client.get("/api/plugins")
    assert resp.status_code in (401, 403)


# -- ``/.well-known/`` paths, public through the shell tier alone (no route row) --------------

_WELL_KNOWN_ROUTES = [
    Route("/.well-known/oauth-protected-resource/{endpoint_path:path}", protected_resource_metadata, methods=["GET"]),
    *_ROUTES,
]
_UNREGISTERED_DOCUMENTS = [
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/.well-known/openid-configuration",
]


@pytest.fixture
def shell_tier_client(guarded_client, monkeypatch):
    return boundary_client(monkeypatch, _WELL_KNOWN_ROUTES, {})


@pytest.mark.parametrize("path", _UNREGISTERED_DOCUMENTS)
def test_unregistered_well_known_document_is_json_404_unauthenticated(shell_tier_client, path):
    resp = shell_tier_client.get(path)
    assert resp.status_code == 404
    assert resp.json() == {"error": "not found"}


def test_deep_link_reaches_the_shell_through_the_shell_tier(shell_tier_client):
    resp = shell_tier_client.get("/agents/settings")
    assert resp.status_code == 200
    assert 'type="importmap"' in resp.text


@pytest.mark.parametrize("path", [*_UNREGISTERED_DOCUMENTS, "/agents/settings"])
def test_unmatched_path_is_denied_with_the_shell_tier_off(guarded_client, monkeypatch, path):
    monkeypatch.setenv("ACCESS_CONTROL_SPA_SHELL_PUBLIC", "false")
    resp = boundary_client(monkeypatch, _WELL_KNOWN_ROUTES, {}).get(path)
    assert resp.status_code == 403
