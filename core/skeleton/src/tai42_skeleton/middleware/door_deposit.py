"""The HTTP doors' deposit: every request that matches a served route enters under that route's door.

One app-level middleware for every HTTP door — the ``api:*`` families, the mounted MCP and
sub-MCP surfaces, each plugin's and each channel's routes, the routes outside ``/api`` — so no
route deposits its own. It matches the request against the route registry's committed generation
— the routes the epoch serves, never the enumeration map of every route the process recorded —
through the same matcher table the rate limiter and the body cap read, and deposits a
:class:`~tai42_contract.states.StateContext` carrying the route's door, no subject, and the
request's acting principal as ``actor``. It sits inside the entry that binds the request's
identity (the access-control gate, or with access control off the deployment principal's entry),
so the principal is the one that entry bound. A request no served route covers deposits nothing;
non-http scopes pass straight through. :func:`route_door` is the one read of a request scope's door: the
request is matched once and its door carried on the scope, so every reader in the stack reads one match.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send
from tai42_contract.states import StateContext

from tai42_skeleton.access_control.path_canon import strip_root_path
from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.app.route_registry import RouteMatcherTable, RouteMetadata, route_registry
from tai42_skeleton.states.context import state_context


def _project_door(meta: RouteMetadata) -> str:
    return meta.door


# The compiled route→door table of the committed route generation.
_door_route_matchers: RouteMatcherTable[str] = RouteMatcherTable(_project_door, route_registry)


def door_for_request(path: str, method: str) -> str | None:
    """The door of the served route covering this request, or ``None`` when no served route covers it."""
    matcher = _door_route_matchers.matcher_for(method, path)
    return matcher.payload if matcher is not None else None


# The scope key the request's matched door is carried under, ``None`` included.
ROUTE_DOOR_SCOPE_KEY = "tai42.route_door"


def route_door(scope: Scope) -> str | None:
    """The door of the served route a request scope addresses, or ``None`` when it has no method or none covers it.

    Matched once per request and carried on the scope, so the identity entry, the deposit and the
    gate's refusal read one match.
    """
    if ROUTE_DOOR_SCOPE_KEY in scope:
        return scope[ROUTE_DOOR_SCOPE_KEY]
    method = scope.get("method")
    door = (
        None
        if method is None
        else door_for_request(strip_root_path(scope["path"], scope.get("root_path", "")), method.upper())
    )
    scope[ROUTE_DOOR_SCOPE_KEY] = door
    return door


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
        door = route_door(scope)
        if door is None:
            await self.app(scope, receive, send)
            return
        with state_context(StateContext(door=door, candidates=None, thread=None, actor=acting_principal())):
            await self.app(scope, receive, send)
