"""The ASGI middleware that authenticates a request, binds its caller's identity, and decides its policy under it.

One acting principal per request: the caller's execution identity — the account's own, or the
minted key's — is rebuilt from its live grants once, after its credential and standing resolve,
and bound before anything renders as the caller, marked a request's and carrying the request's
verified sign-in details. The bind spans the policy decision (a stored
condition renders as the caller's use of it), the resource guard and the route.
"""

import logging
from collections.abc import Callable
from dataclasses import replace

from starlette.authentication import AuthCredentials, AuthenticationError, UnauthenticatedUser
from starlette.requests import HTTPConnection
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from tai42_skeleton.access_control.backend import AccessControlAuthBackend
from tai42_skeleton.access_control.middleware import deny_request
from tai42_skeleton.access_control.request_binding import request_identity_scope
from tai42_skeleton.authz.execution import rebuild_execution_identity
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.middleware.door_deposit import route_door

logger = logging.getLogger(__name__)

# The refusal ``reason`` recorded on the audit line when the caller's identity cannot be bound.
_REASON_IDENTITY_UNBOUND = "identity-unbound"


class AccessDecisionMiddleware:
    """Authenticate, bind the caller's execution identity, decide its policy, then run the app under the bind.

    ``on_error`` renders a refusal of the credential or the policy (an ``AuthenticationError``);
    a websocket is closed instead. A rebuild that finds no authority refuses the request ``503``
    with the bind's one text. An unauthenticated request runs the app with no identity bound.
    """

    def __init__(
        self,
        app: ASGIApp,
        backend: AccessControlAuthBackend,
        on_error: Callable[[HTTPConnection, AuthenticationError], Response],
    ) -> None:
        """Wrap ``app``, deciding each request with ``backend`` and rendering refusals with ``on_error``."""
        self.app = app
        self.backend = backend
        self.on_error = on_error

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Decide the request, then run the wrapped app (http and websocket scopes; others pass through)."""
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        try:
            caller = await self.backend.authenticate(conn)
        except AuthenticationError as exc:
            await self._refuse(conn, exc, scope, receive, send)
            return
        if caller is None:
            scope["auth"], scope["user"] = AuthCredentials(["unauthenticated"]), UnauthenticatedUser()
            await self.app(scope, receive, send)
            return
        scope["auth"], scope["user"] = caller.credentials, caller.user
        user_id = caller.user.token.client_id
        identity = await rebuild_execution_identity(user_id)
        if identity is None:
            refusal = IdentityBindError(door=_request_door(scope), cause="its grants no longer carry authority")
            logger.warning("access_control: denied %s — %s", user_id, refusal)
            await deny_request(scope, receive, send, 503, str(refusal), _REASON_IDENTITY_UNBOUND)
            return
        identity = replace(identity, claims=caller.user.token.claims, is_request=True)
        with request_identity_scope(scope, identity):
            try:
                await self.backend.decide_policy(conn, caller)
            except AuthenticationError as exc:
                await self._refuse(conn, exc, scope, receive, send)
                return
            await self.app(scope, receive, send)

    async def _refuse(
        self, conn: HTTPConnection, exc: AuthenticationError, scope: Scope, receive: Receive, send: Send
    ) -> None:
        response = self.on_error(conn, exc)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1000})
            return
        await response(scope, receive, send)


def _request_door(scope: Scope) -> str:
    """The door of the served route the request addresses, or ``caller`` when no served route covers it."""
    door = route_door(scope)
    return door if door is not None else "caller"
