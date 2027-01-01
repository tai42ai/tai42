"""The manifest doors' authorization action-class, pinned per route.

These routes pin their action class rather than inherit the method-derived read/write:
``GET /api/manifest/preserved`` is a plain ``read`` (markers intact, no resolved secret);
``POST /api/mcp-config/secret-env`` mutates deployment config (writes a secret env value + a
manifest marker), the agents-entries add and remove switch an agent kind on or off, and the
MCP section's writes and one server's reload decide the servers and tools everyone is served,
so each is the admin-only ``fenced`` mutation. This test catches an accidental class flip that
opened one of them onto the grantable surface or fenced the preserved read shut.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.app.route_registry.scan import load_all_routes

_EXPECTED_ACTIONS: dict[tuple[str, str], str] = {
    ("GET", "/api/manifest/preserved"): "read",
    ("POST", "/api/mcp-config"): "fenced",
    ("POST", "/api/mcp-config/entries"): "fenced",
    ("DELETE", "/api/mcp-config/entries/{title}"): "fenced",
    ("PUT", "/api/mcp-config/entries/{title}/tool-filter"): "fenced",
    ("PUT", "/api/mcp-config/entries/{title}/settings"): "fenced",
    ("POST", "/api/mcp-status/{title}/reload"): "fenced",
    ("POST", "/api/mcp-config/secret-env"): "fenced",
    ("POST", "/api/agents-config/entries"): "fenced",
    ("DELETE", "/api/agents-config/entries/{title}"): "fenced",
}


def _actions() -> dict[tuple[str, str], str]:
    return {(method, meta.path): meta.action for meta in load_all_routes() for method in meta.methods}


@pytest.mark.parametrize(("route", "expected"), sorted(_EXPECTED_ACTIONS.items()))
def test_manifest_door_action_class_is_pinned(route: tuple[str, str], expected: str) -> None:
    actions = _actions()
    assert route in actions, f"manifest route {route} is not registered"
    assert actions[route] == expected, f"{route} declares action={actions[route]!r}, expected {expected!r}"


def test_pinned_manifest_doors_are_registered_and_authed() -> None:
    routes = {(method, meta.path): meta for meta in load_all_routes() for method in meta.methods}
    for route in _EXPECTED_ACTIONS:
        assert route in routes, f"manifest route {route} is not registered"
        assert routes[route].authed, f"manifest route {route} must be authed"
