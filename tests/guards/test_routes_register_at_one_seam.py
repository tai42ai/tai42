"""Every HTTP route of the app is registered through ``HttpSurface``.

The public-route rate limiter and the access-control route table cover a route from the moment
the surface records it. A route or an app built beside the surface is recorded nowhere, so
neither covers it.
"""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.instances import Instances, SourceClasses, library_classes
from _whole_repo_checks.served_apps import APP_FACTORIES
from _whole_repo_checks.source_calls import SourceCall, product_calls, product_modules

ROOT = Path(__file__).resolve().parents[2]

_SURFACE = "tai42_skeleton.app.http.HttpSurface."
# The classes of Starlette 1.10 and FastAPI 0.165 that are a route or hold routes.
_CLASSES = {
    "Route",
    "WebSocketRoute",
    "Mount",
    "Host",
    "Router",
    "Starlette",
    "APIRoute",
    "APIWebSocketRoute",
    "APIRouter",
    "FastAPI",
}
_LIBRARIES = {"starlette", "fastapi"}
# The methods of those classes that add a route and no other class has.
_METHODS = {
    "add_route",
    "add_websocket_route",
    "add_api_route",
    "add_api_websocket_route",
    "api_route",
    "include_router",
    "websocket_route",
}
# Those whose name other classes have too, so each counts on one of the classes alone.
_SHARED_METHODS = {
    "delete",
    "frontend",
    "get",
    "head",
    "host",
    "mount",
    "options",
    "patch",
    "post",
    "put",
    "route",
    "trace",
    "websocket",
}
# What hands out such an app or its router: the factories and methods of FastMCP, and the attribute of an app.
_GIVES_AN_APP = {*APP_FACTORIES, "http_app", "router", "sse_app", "streamable_http_app"}


def _makes_a_route(call: SourceCall, classes: SourceClasses, apps: Instances) -> bool:
    if call.name == "custom_route":
        # The surface requires a door for every route; the server's own method takes none.
        return all(keyword.arg != "door" for keyword in call.node.keywords)
    return classes.made_by(call) or call.name in _METHODS or bool(apps.called_on(call, _SHARED_METHODS))


def test_every_route_is_registered_through_the_http_surface() -> None:
    modules = product_modules(ROOT)
    classes = library_classes(modules, _CLASSES, _LIBRARIES)
    apps = Instances(modules, classes, _GIVES_AN_APP)
    doors = [call for call in product_calls(ROOT) if _makes_a_route(call, classes, apps)]
    assert any(door.door.startswith(_SURFACE) for door in doors)
    unguarded = [
        DoorBehaviour.ROUTE_SEAM.unguarded(door.door, door.place, f"{door.name} makes a route beside HttpSurface")
        for door in doors
        if not door.door.startswith(_SURFACE)
    ]
    report = door_report(ROOT, DoorBehaviour.ROUTE_SEAM, unguarded)
    assert not report, report
