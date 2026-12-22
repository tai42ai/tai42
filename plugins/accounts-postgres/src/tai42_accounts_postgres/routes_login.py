"""Public login routes — the ``/api/login/*`` namespace.

Handlers take no settings argument: they reach the injected services through
``service.provider_settings()``. A success body is the contract's
:class:`~tai42_contract.accounts.LoginSession` under ``data``. Login failure is
uniform: unknown email and wrong password both return a generic 401 and run a real
argon2 verify so timing does not enumerate users. Every route declares
``pre_auth=True``: a credential presented on a login route is never verified, so a
stale one cannot lock a caller out of logging in.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_contract.accounts import LoginSession
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door
from tai42_kit.utils.client_address import XFF_HEADER, client_bucket

# Arms the accounts backup-section on_startup hook. Homed HERE (a manifest-loaded
# router module the host imports only post-bind) and NOT in the package __init__ —
# a pre-bind package import must never touch the bound handle. Idempotent: both
# router modules arm it; the hook's registry guard makes the second a no-op.
from tai42_accounts_postgres import backup as _backup  # noqa: F401
from tai42_accounts_postgres import service
from tai42_accounts_postgres.hashing import (
    DUMMY_HASH,
    HashCapacityError,
    hash_password_async,
    verify_password,
)
from tai42_accounts_postgres.rate_limit import RateLimitedError, RateLimiter
from tai42_accounts_postgres.route_wire import error_response, parse_body
from tai42_accounts_postgres.settings import accounts_settings

#: The plugin's public door: the pre-auth password login and invite acceptance.
PUBLIC_PLUGIN_DOOR = DoorDeclaration(
    name="plugin:tai42/accounts-postgres:public",
    identity="public",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="tai42/accounts-postgres",
)
register_door(PUBLIC_PLUGIN_DOOR)

logger = logging.getLogger(__name__)

# The router's resolved absolute mount base, captured at import (the mount binding is
# live only then), so a login form's self-referential submit path follows an operator
# remap of the login route base instead of a hardcoded default.
_MOUNT_BASE = tai42_app.http.mount_base()


def submit_path(relative: str) -> str:
    """The absolute submit path for a login form under the resolved login mount."""
    return f"{_MOUNT_BASE}{relative}"


class PasswordLoginBody(BaseModel):
    """Credentials for ``POST /api/login/password``."""

    email: str
    password: str


class InviteAcceptBody(BaseModel):
    """Set-your-password for ``POST /api/login/invite/accept``."""

    invite_token: str
    password: str
    password_confirm: str


def _now() -> datetime:
    return datetime.now(UTC)


def _client_bucket(request: Request) -> str:
    """The throttle bucket of the client behind ``request``, resolved by the kit under the declared proxy trust."""
    return client_bucket(request.client.host if request.client else None, request.headers.get(XFF_HEADER, ""))


def _limiter() -> RateLimiter:
    return RateLimiter(accounts_settings().redis, accounts_settings())


def _session_response(raw_token: str, user_id: str) -> JSONResponse:
    return JSONResponse({"data": LoginSession(token=raw_token, user_id=user_id).model_dump()})


def _throttled_response(exc: RateLimitedError) -> JSONResponse:
    return JSONResponse(
        {"error": service.too_many_attempts_message(exc.retry_after)},
        status_code=429,
        headers={"Retry-After": str(exc.retry_after)},
    )


def _hash_capacity_response() -> JSONResponse:
    retry_after = max(1, math.ceil(accounts_settings().login_hash_wait_seconds))
    return JSONResponse(
        {"error": "Server busy, please retry shortly"},
        status_code=503,
        headers={"Retry-After": str(retry_after)},
    )


@tai42_app.http.custom_route(
    "/password",
    door=PUBLIC_PLUGIN_DOOR.name,
    methods=["POST"],
    summary="Log in with email and password",
    tags=["login"],
    request_model=PasswordLoginBody,
    response_model=LoginSession,
    pre_auth=True,
)
async def login_password(request: Request) -> Response:
    """Verify email + password and mint a session.

    Throttling is failures-only. Unknown email, a NULL password hash (un-accepted
    invite), a disabled account, and a wrong password all return the same generic
    401 and all run a real argon2 verify so timing is uniform.
    """
    body, error = await parse_body(request, PasswordLoginBody)
    if error is not None:
        return error
    if body is None:
        raise AssertionError

    email = service.normalize_email(body.email)
    ip = _client_bucket(request)
    store = service.users_store()
    user = await store.get_by_email(email)

    try:
        if user is None or user["password_hash"] is None or user["disabled"]:
            # Uniform argon2 work on every non-viable account (timing safety).
            await verify_password(DUMMY_HASH, body.password)
            matched = False
        else:
            matched = await verify_password(user["password_hash"], body.password)
    except HashCapacityError:
        return _hash_capacity_response()

    if not matched:
        try:
            await _limiter().record_failure(email, ip)
        except RateLimitedError as exc:
            return _throttled_response(exc)
        return error_response("Invalid credentials", 401)

    if user is None:
        raise AssertionError
    await _limiter().clear(email)
    raw = await service.mint_session(user["user_id"])
    return _session_response(raw, user["user_id"])


@tai42_app.http.custom_route(
    "/invite/accept",
    door=PUBLIC_PLUGIN_DOOR.name,
    methods=["POST"],
    summary="Accept an invite and set a password",
    tags=["login"],
    request_model=InviteAcceptBody,
    response_model=LoginSession,
    pre_auth=True,
)
async def login_invite_accept(request: Request) -> Response:
    """Consume an invite, set the user's first password, and mint a session.

    The invite is consumed atomically (single-use, TTL enforced in the UPDATE); a
    miss returns a generic 400 with the detailed cause server-logged first.
    """
    body, error = await parse_body(request, InviteAcceptBody)
    if error is not None:
        return error
    if body is None:
        raise AssertionError

    ip = _client_bucket(request)
    too_short = service.password_too_short(body.password)
    if too_short is not None:
        return error_response(too_short, 422)
    if body.password != body.password_confirm:
        return error_response("Passwords do not match", 422)

    user_id = await service.invites_store().consume(service.invite_token_hash(body.invite_token), _now())
    if user_id is None:
        logger.warning("accounts: invite consume miss (unknown/expired/consumed/password already set) from ip=%s", ip)
        # A replayed or guessed invite is a security signal — throttle per IP.
        try:
            await _limiter().record_failure(None, ip)
        except RateLimitedError as exc:
            return _throttled_response(exc)
        return error_response("Invalid or expired invite", 400)

    password_hash = await hash_password_async(body.password)
    await service.users_store().set_password_hash(user_id, password_hash)
    raw = await service.mint_session(user_id)
    return _session_response(raw, user_id)
