"""The HTTP doors' deposit: every request that matches a registered route enters under that route's door.

One app-level middleware for every HTTP door — the ``api:*`` families, the mounted MCP and
sub-MCP surfaces, each plugin's and each channel's routes, the routes outside ``/api`` — so no
route deposits its own. It matches the request against the route registry (the same matcher table
the rate limiter and the body cap read) and deposits a :class:`~tai42_contract.states.StateContext`
carrying the route's door, no subject, and the request's acting principal as ``actor``. It sits
inside the entry that binds the request's identity (the access-control gate, or with access control
off the deployment principal's entry), so the principal is the one that entry bound. A request no registered
route covers deposits nothing; non-http scopes pass straight through.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send
from tai42_contract.states import StateContext

from tai42_skeleton.access_control.path_canon import strip_root_path
from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.app.route_registry import RouteMatcherTable, RouteMetadata, load_all_routes, route_registry
from tai42_skeleton.states.context import state_context


def _project_door(meta: RouteMetadata) -> str:
    return meta.door


# The compiled route→door table, memoized against the registry version that produced it.
_door_route_matchers: RouteMatcherTable[str] = RouteMatcherTable(
    _project_door,
    load_routes=lambda: load_all_routes(),
    version_of=lambda: route_registry.version,
)


def door_for_request(path: str, method: str) -> str | None:
    """The door of the registered route covering this request, or ``None`` when no route covers it."""
    matcher = _door_route_matchers.matcher_for(method, path)
    return matcher.payload if matcher is not None else None


def request_door(scope: Scope) -> str:
    """The door of the registered route the request addresses, or ``caller`` when no route covers it."""
    method = scope.get("method")
    door = (
        door_for_request(strip_root_path(scope["path"], scope.get("root_path", "")), method.upper())
        if method is not None
        else None
    )
    return door if door is not None else "caller"


class DoorDepositMiddleware:
    """Deposit the matched route's door as the request's state context."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the inner ASGI ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the request under its route's door, or untouched when no route covers it."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        door = door_for_request(strip_root_path(scope["path"], scope.get("root_path", "")), scope["method"].upper())
        if door is None:
            await self.app(scope, receive, send)
            return
        with state_context(StateContext(door=door, candidates=None, thread=None, actor=acting_principal())):
            await self.app(scope, receive, send)
