"""App-level request body-size cap — the backstop on every route.

Public routes read their bodies bounded already (a 64 KiB-class cap); the AUTHED
routes read the whole body unbounded (``request.json()`` and friends). This
middleware caps EVERY route in one place: the running total of the ACTUAL body
bytes read is bounded (never a client-declared ``Content-Length``, which is
advisory), and an over-cap request is answered with 413, loudly — never a
silently truncated stream.

The escape signal is a module-private ``_BodyTooLargeError`` that subclasses
``Exception`` DIRECTLY, never ``ValueError``: several routes wrap
``request.json()`` in ``except ValueError`` (``routers/backup.py``,
``routers/_tool_call.py``), so a ``ValueError``-based escape would be swallowed
into a 400 and the 413 would never fire. Raised from the wrapped ``receive`` and
caught around the inner app: before response-start it is converted to a 413,
after start it is re-raised (the stream cannot be un-sent).

This runs INSIDE the base app's own Starlette stack (via the base-app middleware
list, so it sits inside that app's ``ServerErrorMiddleware``): the over-cap escape
must reach this handler and become a 413 before any error middleware turns the
raised ``_BodyTooLargeError`` into a 500. Always on; the app-wide cap is tuned via
``TAI_BODY_LIMIT_MAX_BODY_BYTES``.

A route MAY declare its own bound in place of the app cap: a number,
``DeclaredRouteMetadata.max_body_bytes`` (a media upload route capped per-kind by the
ingestion seam), or ``DeclaredRouteMetadata.resolve_max_body_bytes``, awaited per request
with the matched path parameters before any of the body is read. The matched route's bound
drives BOTH the up-front Content-Length reject and the running-total guard, so that ONE route
streams a large payload while every other route keeps the app cap — never a global raise; its
declared ``max_body_refusal`` is the 413's text past that bound. A route declaring none keeps
the app cap, whatever another route that also matches its paths declares. The per-route bounds are
compiled into a table memoized against the route registry version.

The bound itself is :func:`call_with_body_bound`, for a surface outside that stack to hold its
own requests to a cap and to answer the 413 in its own form.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.registry import route_registry
from tai42_skeleton.app.route_registry.route_matchers import RouteMatcherTable
from tai42_skeleton.settings.body_limit import body_limit_settings


class _BodyTooLargeError(Exception):
    """Internal escape raised once the accumulated body exceeds the cap.

    Subclasses ``Exception`` DIRECTLY (never ``ValueError``) so a route's
    ``except ValueError`` around ``request.json()`` cannot swallow it into a 400.
    """


@dataclass(frozen=True, slots=True)
class _RouteBodyCap:
    """A route's declared body bound and the 413 text past it (``None``: the middleware's own).

    The bound is a number, or its resolver from the request's path parameters.
    """

    bound: int | Callable[[Mapping[str, str]], Awaitable[int]]
    refusal: str | None


def _project_body_cap(meta: RouteMetadata) -> _RouteBodyCap | None:
    """A route's declared per-route body bound, or ``None`` when it declares none."""
    bound = meta.max_body_bytes if meta.resolve_max_body_bytes is None else meta.resolve_max_body_bytes
    return None if bound is None else _RouteBodyCap(bound=bound, refusal=meta.max_body_refusal)


# The compiled per-route body-bound table of the committed route generation: a reload commits a
# new generation and bumps the registry version, so the next request rebuilds from the
# declarations of the routes the epoch serves.
_body_limit_route_matchers_obj: RouteMatcherTable[_RouteBodyCap] = RouteMatcherTable(_project_body_cap, route_registry)


async def _body_bound_of(scope: Scope) -> tuple[int, str]:
    """The body bound covering this request and the 413 text past it: the route's declared one, else the app's."""
    found = _body_limit_route_matchers_obj.match_for(scope)
    if found is None:
        cap = body_limit_settings().max_body_bytes
        return cap, f"request body exceeds TAI_BODY_LIMIT_MAX_BODY_BYTES ({cap} bytes)"
    matcher, matched = found
    route_cap = matcher.payload
    cap = route_cap.bound
    if not isinstance(cap, int):
        cap = await cap(matcher.path_params(scope, matched))
    return cap, route_cap.refusal or f"request body exceeds this route's declared limit ({cap} bytes)"


def _reset_body_limit_route_matchers_cache() -> None:
    """Drop the memoized table so the next request recompiles it.

    Production invalidation rides the registry version; this is for a test that swaps the
    route surface underneath the middleware without recording into the live registry.
    """
    _body_limit_route_matchers_obj.reset()


def _declared_length_over_cap(scope: Scope, cap: int) -> bool:
    """Whether the advisory ``Content-Length`` header already declares a body over the cap.

    The header is advisory, so this only powers the up-front reject; the real bound
    is the running total of body bytes actually read.
    """
    declared = Headers(scope=scope).get("content-length")
    if declared is None:
        return False
    try:
        declared_len = int(declared)
    except ValueError:
        return False
    return declared_len > cap


async def call_with_body_bound(
    app: ASGIApp, scope: Scope, receive: Receive, send: Send, *, cap: int, refusal: Callable[[], Response]
) -> None:
    """Run ``app`` on an HTTP request whose body may hold ``cap`` bytes, answering ``refusal()`` past them.

    An over-cap body met after ``app`` started its response raises: the stream cannot be un-sent.
    """
    # Up-front reject: a declared Content-Length already over the cap is
    # refused before a single body byte is read.
    if _declared_length_over_cap(scope, cap):
        await refusal()(scope, receive, send)
        return

    received = 0

    async def limited_receive() -> Message:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > cap:
                raise _BodyTooLargeError
        return message

    response_started = False

    async def tracking_send(message: Message) -> None:
        nonlocal response_started
        if message["type"] == "http.response.start":
            response_started = True
        await send(message)

    try:
        await app(scope, limited_receive, tracking_send)
    except _BodyTooLargeError:
        if response_started:
            # The response head is already on the wire; the stream cannot be
            # un-sent, so surface the over-cap loudly rather than truncate.
            raise
        await refusal()(scope, receive, send)


def _json_refusal(text: str) -> JSONResponse:
    """The platform's own 413."""
    return JSONResponse({"error": text}, status_code=413, headers={"Cache-Control": "no-store"})


class BodyLimitMiddleware:
    """Caps every request body at ``TAI_BODY_LIMIT_MAX_BODY_BYTES`` actual bytes.

    Over-cap answers 413. Non-http scopes pass straight through.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap the inner ASGI ``app``."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Cap this request's body, converting an over-cap read into a 413 before response start."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # A route that declares its own bound (a per-kind media upload route) caps at THAT
        # bound; every other route caps at the app-wide default — never a global raise.
        cap, text = await _body_bound_of(scope)
        await call_with_body_bound(self.app, scope, receive, send, cap=cap, refusal=partial(_json_refusal, text))
