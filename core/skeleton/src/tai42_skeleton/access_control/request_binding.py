"""What an authenticated request binds for the work it carries, and the same bind for a call of an MCP session.

A request binds its caller's execution identity (:func:`request_identity_scope`) and the caller facts the
edge decided (:func:`request_caller_scope`). An MCP session runs in the context of the request that opened
it, so a call of the session starts under that request's bind; :func:`carried_call_scope` gives it the bind of
the request that carries it, found on that request's own ASGI scope.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from tai42_contract.access_control.context import reset_request_user_id, set_request_user_id

from tai42_skeleton.access_control.request_scopes import (
    reset_request_effective_scopes,
    reset_request_identity_claims,
    reset_request_is_admin,
    set_request_effective_scopes,
    set_request_identity_claims,
    set_request_is_admin,
)
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.execution_identity import get_execution_identity

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection
    from starlette.types import Scope

    from tai42_skeleton.access_control.user import TaiUser
    from tai42_skeleton.authz.identity import CallerIdentity

# The ASGI scope key a request's bound identity travels under, to every message the request carries.
_IDENTITY_SCOPE_KEY = "tai42.request_identity"


@contextmanager
def request_identity_scope(scope: Scope, identity: CallerIdentity) -> Iterator[None]:
    """Bind ``identity`` as the execution identity of the request of ``scope``, and note it on that scope."""
    scope[_IDENTITY_SCOPE_KEY] = identity
    with execution_identity_scope(identity):
        yield


@contextmanager
def request_caller_scope(user: TaiUser) -> Iterator[None]:
    """Bind ``user``'s id and, as a set with it, the caller facts the edge already decided.

    The facts are the owner-attenuated effective scopes, never an owned key's own, the verified token
    claims and the admin verdict, so a decision on the request caller reads what the edge read.
    """
    user_token = set_request_user_id(user.token.client_id)
    scopes_token = set_request_effective_scopes(tuple(user.token.scopes))
    claims_token = set_request_identity_claims(user.token.claims)
    is_admin_token = set_request_is_admin(user.is_admin)
    try:
        yield
    finally:
        reset_request_user_id(user_token)
        reset_request_effective_scopes(scopes_token)
        reset_request_identity_claims(claims_token)
        reset_request_is_admin(is_admin_token)


@contextmanager
def carried_call_scope(request: HTTPConnection | None) -> Iterator[None]:
    """Run an MCP call under the bind of ``request``, the one that carries it.

    Only a bind another request made is replaced: a run that bound an identity of its own keeps it. For a
    call no authenticated request carries, the execution identity is bound without the sign-in details of the
    request whose context it runs in.
    """
    bound = get_execution_identity()
    if bound is None or not bound.is_request:
        yield
        return
    identity = None if request is None else request.scope.get(_IDENTITY_SCOPE_KEY)
    if request is None or identity is None:
        with execution_identity_scope(bound.past_request()):
            yield
        return
    with execution_identity_scope(identity), request_caller_scope(request.scope["user"]):
        yield
