"""A real server over the routes a test names, and the router's own answer to a request."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Match
from starlette.types import Message
from tai42_kit.doors import register_door
from tests._route_door import TEST_ROUTES_DOOR

from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.server import TaiMCP

SPA = "/{spa_path:path}"

type RouteRow = tuple[str, str, bool]


def _handler(path: str, public: bool) -> Callable[[Request], Awaitable[Response]]:
    """A handler answering with the ``path`` of its own route and whether that route is ``public``."""

    async def answer(request: Request) -> Response:
        """Name the route that ran."""
        return JSONResponse({"data": path, "public": public})

    return answer


def route_server(*rows: RouteRow, spa: bool = True) -> TaiMCP:
    """A server serving ``rows`` (method, path, public), registered in that order, then the Studio catch-all."""
    route_registry.reset_generation()
    register_door(TEST_ROUTES_DOOR)
    server = TaiMCP(name="serving-order-probe", version="1")
    surface = server._http_surface
    for method, path, public in [*rows, *([("GET", SPA, True)] if spa else [])]:
        surface.custom_route(
            path,
            [method],
            door=TEST_ROUTES_DOOR.name,
            summary="s",
            tags=["t"],
            response_model=None,
            no_body_reason="test fixture: response body not under test",
            authed=not public,
            action="read" if method == "GET" else "write",
        )(_handler(path, public))
    if spa:
        surface.use_spa_fallback_route(SPA)
    return server


def request_scope(method: str, path: str) -> dict[str, Any]:
    return {"type": "http", "method": method, "path": path, "raw_path": path.encode("ascii"), "root_path": ""}


def run_by_the_router(built: Any, method: str, path: str) -> str | None:
    """The path of the route the built app runs for the request: a handler's template, a mount's prefix."""
    for route in built.mcp_lifespan_app.router.routes:
        if route.matches(request_scope(method, path))[0] is Match.FULL:
            return route.path
    return None


async def answered_by_the_router(built: Any, method: str, path: str) -> str | None:
    """The route that answers: the one the app runs, or the one at the address its router redirects to."""
    runs = run_by_the_router(built, method, path)
    if runs is not None:
        return runs
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        **request_scope(method, path),
        "headers": [],
        "query_string": b"",
        "server": ("probe", 80),
        "scheme": "http",
    }
    await built.mcp_lifespan_app.router.app(scope, receive, send)
    if sent[0]["status"] != 307:
        return None
    location = dict(sent[0]["headers"])[b"location"].decode()
    return run_by_the_router(built, method, urlsplit(location).path)


def served_path(meta: RouteMetadata) -> str:
    """The path of ``meta``'s route as the router holds it: a mount's is its prefix."""
    return meta.path.removesuffix("/{path:path}") if meta.mounted else meta.path
