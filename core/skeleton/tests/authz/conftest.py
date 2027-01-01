"""The authz suite's recorded routes — the probe routes every test dispatches at and the fenced templated
route with the grantable route shadowing it — and the policy store over the config routes and two callers."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from starlette.requests import Request
from starlette.responses import Response
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.access_control import role_grants as role_grants_module
from tai42_skeleton.access_control.role_gate import reset_route_index
from tai42_skeleton.access_control.role_surface import EDITOR_JQ
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_action import RouteAction

from .._fakes.access_control_gate import set_access_control
from ..access_control.conftest import FakeAccessControlPg, FakeRedis, install_access_control_stores

# The config routes the caller-fence policy store maps to one scope: the secret env dump (GET, and its
# fenced POST) and a grantable read beside it.
SECRET_PATH = "/api/config/env"
GRANTABLE_PATH = "/api/config/mode"
_CONFIG_SCOPE = "config"

# The routes the suite's probe operations are registered at — all grantable ``write``.
PROBE_ROUTES = ("/api/things/wipe", "/api/things/write", "/api/things/read")
PROBE_METHOD = "POST"

# An admin-only route with a caller-filled path segment, plus a grantable route that
# SHADOWS one instantiation of it.
FENCED_TEMPLATE_ROUTE = "/api/things/{target}/fenced"
SHADOW_ROUTE = "/api/things/shadow/fenced"


async def _probe_handler(request: Request) -> Response:
    """The probe route's handler; never serves a request. It exists so the recorded row is
    the one a real adapter registration produces."""
    return Response()


@contextmanager
def _recorded_routes(paths: tuple[str, ...], action: RouteAction):
    """Record ``paths`` as ``POST`` routes of class ``action`` for the duration.

    Only those rows are dropped afterwards — restoring a whole registry snapshot would
    delete the rows the routers record on their once-per-process import. The resolver index
    is rebuilt on both edges.
    """
    for path in paths:
        route_registry.record(
            path=path,
            methods=[PROBE_METHOD],
            name=f"probe{path.replace('/', '_')}",
            handler=_probe_handler,
            summary="The authz suite's probe route",
            tags=["things"],
            authed=True,
            request_model=None,
            response_model=None,
            no_body_reason="test fixture: response body not under test",
            action=action,
            door=TEST_ROUTES_DOOR.name,
        )
    reset_route_index()
    try:
        yield
    finally:
        for path in paths:
            del route_registry._routes[path, (PROBE_METHOD,)]
        reset_route_index()


@pytest.fixture(autouse=True)
def probe_routes():
    """Record the suite's probe routes as the operations adapter does.

    The tool edge pins every dispatch to the operation's OWN registered route, so a probe
    whose route template no registered route answers would be denied.
    """
    with _recorded_routes(PROBE_ROUTES, "write"):
        yield


@pytest.fixture
def fenced_template_route():
    """The admin-only templated route the path-argument tests dispatch at, plus the
    grantable route shadowing one instantiation of it."""
    with _recorded_routes((SHADOW_ROUTE,), "write"), _recorded_routes((FENCED_TEMPLATE_ROUTE,), "fenced"):
        yield


@pytest.fixture
def config_route_policies(monkeypatch: pytest.MonkeyPatch) -> FakeAccessControlPg:
    """A faked policy store carrying the config routes and the two callers.

    ``editor-key`` clears both base-tier terms on every config path, so any deny it takes is
    the per-tag LEVEL pass alone; ``root`` is admin (unowned, condition-free ``"*"``).
    Access control is on: a caller's dispatch is decided only then.
    """
    set_access_control(monkeypatch, enable=True)
    pg = FakeAccessControlPg()
    redis = FakeRedis()
    pg.add_route(SECRET_PATH, _CONFIG_SCOPE)
    pg.add_route(GRANTABLE_PATH, _CONFIG_SCOPE)
    pg.add_policy("editor-key", scopes=["*"], condition={"content": EDITOR_JQ})
    pg.add_policy("root", scopes=["*"])
    install_access_control_stores(monkeypatch, pg, redis)
    # Route index and grant cache are process-global; rebuild against this test's registry.
    reset_route_index()
    role_grants_module.reset_role_grants_cache()
    return pg
