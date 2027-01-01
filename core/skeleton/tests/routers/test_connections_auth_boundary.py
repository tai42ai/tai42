"""The connections router's and the vendor-app doors' auth boundary, pinned with access control ENABLED.

Every ``/api/connections/*`` door lists connections or starts, deletes, reconnects, shares or
reconfigures a connection (which can carry its credential), and every vendor-app door sets, reads or
removes a vendor app, so all are AUTHED. Each
asserts an unauthenticated request is denied before the handler runs. ``oauth/complete`` is
included: it mutates connection state and is authed like the rest.
"""

from __future__ import annotations

import pytest
from starlette.routing import Route

import tai42_skeleton.routers.connections as router
import tai42_skeleton.routers.connectors as connectors

from ._auth_boundary import AUTHED, boundary_client

_VENDOR_APP = "/api/connectors/{connector_id}/vendor-app"

_ROUTES = [
    Route("/api/connections", router.connections, methods=["GET"]),
    Route("/api/connections/start", router.start_connect, methods=["POST"]),
    Route("/api/connections/{connection_id}", router.connection, methods=["GET"]),
    Route("/api/connections/{connection_id}", router.disconnect, methods=["DELETE"]),
    Route("/api/connections/{connection_id}/reconnect", router.reconnect, methods=["POST"]),
    Route("/api/connections/{connection_id}/confirm-ask", router.confirm_ask, methods=["POST"]),
    Route("/api/connections/{connection_id}/list-tools", router.list_connection_tools, methods=["POST"]),
    Route("/api/connections/{connection_id}/sub-services", router.patch_sub_services, methods=["PUT"]),
    Route("/api/connections/{connection_id}/settings", router.set_connection_settings, methods=["PUT"]),
    Route("/api/connections/{connection_id}/share", router.share_connection, methods=["POST"]),
    Route("/api/connections/{connection_id}/unshare", router.unshare_connection, methods=["POST"]),
    Route("/api/connections/oauth/complete", router.oauth_complete, methods=["POST"]),
    Route(_VENDOR_APP, connectors.put_vendor_app, methods=["PUT"]),
    Route(_VENDOR_APP, connectors.get_vendor_app, methods=["GET"]),
    Route(_VENDOR_APP, connectors.delete_vendor_app, methods=["DELETE"]),
    Route(f"{_VENDOR_APP}/discovery", connectors.discover_vendor_app, methods=["GET"]),
]
_STANCES = {
    r"/api/connections": AUTHED,
    r"/api/connections/[^/]+": AUTHED,
    r"/api/connections/[^/]+/[^/]+": AUTHED,
    r"/api/connectors/[^/]+/vendor-app": AUTHED,
    r"/api/connectors/[^/]+/vendor-app/discovery": AUTHED,
}

_APP = "/api/connectors/acme/vendor-app"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/connections"),
        ("POST", "/api/connections/start"),
        ("GET", "/api/connections/abc"),
        ("DELETE", "/api/connections/abc"),
        ("POST", "/api/connections/abc/reconnect"),
        ("POST", "/api/connections/abc/confirm-ask"),
        ("POST", "/api/connections/abc/list-tools"),
        ("PUT", "/api/connections/abc/sub-services"),
        ("PUT", "/api/connections/abc/settings"),
        ("POST", "/api/connections/abc/share"),
        ("POST", "/api/connections/abc/unshare"),
        ("POST", "/api/connections/oauth/complete"),
        ("PUT", _APP),
        ("GET", _APP),
        ("DELETE", _APP),
        ("GET", f"{_APP}/discovery"),
    ],
)
def test_every_door_rejects_a_request_without_auth(monkeypatch, method, path):
    client = boundary_client(monkeypatch, _ROUTES, _STANCES)
    assert client.request(method, path, json={} if method in ("POST", "PUT", "PATCH") else None).status_code in (
        401,
        403,
    )


# The REAL authed stance of each registered connections route, keyed by (path, methods). The tests
# below pin the actual registration metadata the OpenAPI emitter and the auth middleware both consume,
# so an ``authed=False`` slip on any door fails here; the hand-built app above never reads it.
_REGISTERED_AUTHED = {
    ("/api/connections", ("GET",)): True,
    ("/api/connections/start", ("POST",)): True,
    ("/api/connections/{connection_id}", ("DELETE",)): True,
    ("/api/connections/{connection_id}", ("GET",)): True,
    ("/api/connections/{connection_id}/reconnect", ("POST",)): True,
    ("/api/connections/{connection_id}/confirm-ask", ("POST",)): True,
    ("/api/connections/{connection_id}/list-tools", ("POST",)): True,
    ("/api/connections/{connection_id}/sub-services", ("PUT",)): True,
    ("/api/connections/{connection_id}/settings", ("PUT",)): True,
    ("/api/connections/{connection_id}/share", ("POST",)): True,
    ("/api/connections/{connection_id}/unshare", ("POST",)): True,
    ("/api/connections/oauth/complete", ("POST",)): True,
    ("/api/connections/tokens/reencrypt", ("POST",)): True,
}


def test_registered_routes_match_declared_auth_stance():
    from tai42_skeleton.app.route_registry.scan import load_api_routes

    actual = {
        (meta.path, meta.methods): meta.authed for meta in load_api_routes() if meta.path.startswith("/api/connections")
    }
    assert actual == _REGISTERED_AUTHED


def test_the_vendor_app_doors_are_registered_authed():
    from tai42_skeleton.app.route_registry.scan import load_api_routes

    doors = {(meta.path, meta.methods): meta.authed for meta in load_api_routes() if "/vendor-app" in meta.path}
    assert doors == {
        (_VENDOR_APP, ("PUT",)): True,
        (_VENDOR_APP, ("GET",)): True,
        (_VENDOR_APP, ("DELETE",)): True,
        (f"{_VENDOR_APP}/discovery", ("GET",)): True,
    }
