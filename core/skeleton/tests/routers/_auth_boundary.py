"""Shared wiring for the router auth-boundary tests.

Each boundary test stands a minimal Starlette app carrying only the router's
routes plus the real :class:`AuthAdapter` middleware stack, with access control
ENABLED. A fake access-control store resolves each route to either a protected
scope (AUTHED — an unauthenticated request is denied 401/403 before the handler
runs) or the public resource id (PUBLIC — the handler is reached with no
credential). The point is to pin the intended stance so a future accidental
auth-flip is caught.

A route DECLARED public at registration (``authed=False``) is public by its own
declaration, which the verifier resolves ABOVE the route table — so a PUBLIC
stance here matches that declaration, and an AUTHED stance only governs a route
the application does not declare public.
"""

from __future__ import annotations

from collections.abc import Mapping

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.settings import AccessControlSettings

from .._fakes.access_control_gate import set_access_control
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

AUTHED = "authed"
PUBLIC = "public"


def _serve_access_control_from_routes(monkeypatch, route_strings: Mapping[str, str]) -> None:
    """Serve the access-control stores from a Postgres holding one route row per ``{url: scope_id}`` entry of
    ``route_strings`` and an empty Redis (policy version 0, no live context)."""
    pg = FakeAccessControlPg()
    for url, scope_id in route_strings.items():
        pg.add_route(url, scope_id)
    install_access_control_stores(monkeypatch, pg, FakeRedis())


def boundary_client(
    monkeypatch,
    routes: list[Route],
    stances: Mapping[str, str],
) -> TestClient:
    """Build a TestClient over ``routes`` guarded by the real auth stack.

    ``stances`` maps each route's path pattern (a regex, matched by the verifier)
    to :data:`AUTHED` or :data:`PUBLIC`. Each pattern gets its own canonical template
    key, so the PG store resolves an AUTHED pattern to a protected scope and a
    PUBLIC pattern to the settings' public resource id. Turns access control on.
    """
    set_access_control(monkeypatch, enable=True)
    # ``path_patterns`` maps a route regex -> its template KEY, a canonical path the route
    # table can hold; one key per pattern keeps the map one-to-one.
    templates = {pattern: f"/stance-{index}" for index, pattern in enumerate(stances)}
    ac_settings = AccessControlSettings(path_patterns=templates)

    # The verifier resolves each matched pattern's template to its stored resource id
    # through the PG store; seed one route row per pattern.
    _serve_access_control_from_routes(
        monkeypatch,
        {
            templates[pattern]: ac_settings.public_resource_id if stance == PUBLIC else f"{pattern}-protected"
            for pattern, stance in stances.items()
        },
    )

    app = Starlette(routes=routes, middleware=AuthAdapter(ac_settings).get_middleware())
    return TestClient(app)
