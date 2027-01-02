"""The seeded editor/viewer ceilings and the role gate draw the same reach over the control plane.

A route's ``role_reach`` says what opens it for a non-admin role; the ceiling decides the same
request from its path, its method and its route's self-service declaration. A self-service route
an action class reserves for an administrator is the one place the two part: the ceiling admits
it and the class refuses it.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import cast

import pytest
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.access_control.path_canon import canonicalize_path, under_prefix
from tai42_skeleton.access_control.role_gate import role_reach
from tai42_skeleton.access_control.role_surface import EDITOR_JQ, VIEWER_JQ
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.scan import load_all_routes
from tai42_skeleton.app.route_registry.serving_order import served_methods
from tai42_skeleton.routers.paths import AUTH_API_PREFIX

_TEMPLATE_SEGMENT = re.compile(r"\{([^}:]+)(:path)?\}")


def _probe(template: str) -> str:
    """A concrete request path the template serves: each parameter filled with a sample segment."""
    return _TEMPLATE_SEGMENT.sub(lambda m: "a/b" if m.group(2) else "sample", template)


def _control_plane_routes() -> list[RouteMetadata]:
    routes = [meta for meta in load_all_routes() if meta.authed and not meta.mounted]
    return [meta for meta in routes if under_prefix(canonicalize_path(meta.path), AUTH_API_PREFIX)]


async def _admits(jq: str, path: str, method: str, *, self_service: bool) -> bool:
    request = {"path": path, "method": method, "self_service": self_service}
    return (await run_jq_first(jq, {"request": request})) is True


@pytest.mark.parametrize(
    ("path", "outside"),
    [("/api/auth", False), ("/api/auth/x", False), ("/api/auth0/x", True), ("/api/authors", True), ("/api/x", True)],
)
@pytest.mark.usefixtures("empty_jq_library")
async def test_the_ceiling_text_and_the_role_gate_fence_the_same_addresses(path: str, outside: bool) -> None:
    for jq in (EDITOR_JQ, VIEWER_JQ):
        assert await _admits(jq, path, "GET", self_service=False) is outside
    meta = cast(RouteMetadata, SimpleNamespace(path=path, authed=True, action="read", self_service=False))
    assert (role_reach(meta) == "level") is outside


@pytest.mark.usefixtures("empty_jq_library")
async def test_the_ceilings_admit_exactly_the_control_plane_routes_a_role_keeps() -> None:
    routes = _control_plane_routes()
    reaches = {(role_reach(meta), meta.self_service) for meta in routes}
    assert reaches == {("self_service", True), ("admin_only", True), ("admin_only", False)}
    mismatches = [
        (method, meta.path)
        for meta in routes
        for method in sorted(served_methods(meta.methods))
        for jq in (EDITOR_JQ, VIEWER_JQ)
        if await _admits(jq, _probe(canonicalize_path(meta.path)), method, self_service=meta.self_service)
        is not meta.self_service
    ]
    assert mismatches == []
