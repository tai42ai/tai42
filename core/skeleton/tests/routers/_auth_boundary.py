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
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from tai42_skeleton.access_control import policy as policy_module
from tai42_skeleton.access_control.adapter import AuthAdapter
from tai42_skeleton.access_control.settings import AccessControlSettings

from .._fakes.access_control_gate import set_access_control
from ..access_control.conftest import FakeAccessControlPg, install_access_control_pg

AUTHED = "authed"
PUBLIC = "public"


class _VersionRedis:
    """A stand-in for the verifier's plain-Redis policy-version read: ``get`` on
    the version key answers ``None`` (version 0). Routes/patterns now come from the
    PG store, so this fake only serves the version counter."""

    async def get(self, key: str) -> str | None:
        return None


def wire_store_from_route_strings(monkeypatch, route_strings: Mapping[str, str]) -> None:
    """Seed the PG store the verifier now reads routes from.

    ``route_strings`` is a ``{url: scope_id}`` map; each key is the store row's
    ``url``. For boundary tests, call this so the route resolution hits the fake
    store, not a real Postgres."""
    # The policy store resolves its Postgres through the registry; a fake transport
    # models a configured deployment, so the default database must be on.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")
    pg = FakeAccessControlPg()
    for key, scope_id in route_strings.items():
        pg.add_route(key, scope_id)
    install_access_control_pg(monkeypatch, pg)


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
    pg = FakeAccessControlPg()
    for pattern, stance in stances.items():
        scope_id = ac_settings.public_resource_id if stance == PUBLIC else f"{pattern}-protected"
        pg.add_route(templates[pattern], scope_id)

    @asynccontextmanager
    async def version_ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield _VersionRedis()

    # The policy store resolves its Postgres through the registry; a fake transport
    # models a configured deployment, so the default database must be on.
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "test")
    monkeypatch.setattr(policy_module, "client_ctx", version_ctx)
    install_access_control_pg(monkeypatch, pg)

    app = Starlette(routes=routes, middleware=AuthAdapter(ac_settings).get_middleware())
    return TestClient(app)
