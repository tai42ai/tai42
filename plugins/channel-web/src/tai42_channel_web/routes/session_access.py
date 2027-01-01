"""The caller's session and the store gate.

Read the chat a body names, resolve that chat's cookie to its registration, decide whether
it serves a route, mint a fresh one, and refuse when no store is configured.
"""

from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_kit.utils.client_address import XFF_HEADER, client_bucket

from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.routes.dtos import IdentityBody
from tai42_channel_web.routes.envelope import _as_model, _error
from tai42_channel_web.session import (
    is_cross_origin,
    mint_session_token,
    mint_visitor_id,
    session_token,
    set_session_cookie,
)
from tai42_channel_web.settings import WebSettings, web_redis_settings
from tai42_channel_web.store.registrations import (
    SessionRecordError,
    SessionRegistration,
    register_session,
    resolve_session,
)

logger = logging.getLogger(__name__)

# The page recognises this code and stops reconnecting: no store means no session
# registration, no transcript, and no stream — the whole channel is switched off.
_STORE_OFF = "web channel store is not configured"
_STORE_OFF_CODE = "web_transcript_store_off"

# The page recognises this code and re-opens the chat URL to be minted a session.
# It answers BOTH "your cookie resolves to nothing" and "your session was minted on
# another web route": the wording covers each, and reloading the chat page is the
# cure for both.
_SESSION_MISSING = "no visitor session for this conversation; reload the chat page"
_SESSION_MISSING_CODE = "session_missing"

_CROSS_ORIGIN = "cross-origin request refused"
_CROSS_ORIGIN_CODE = "origin_mismatch"


def _store_configured() -> bool:
    """Whether a store is configured.

    Without one a session cannot be registered, so every door but the asset door refuses
    with 501.
    """
    return bool(web_redis_settings().redis_url)


def _store_off() -> JSONResponse | None:
    """That 501 as the API doors answer it, or ``None`` when a store IS configured."""
    if _store_configured():
        return None
    return _error(_STORE_OFF, 501, _STORE_OFF_CODE)


def _visitor_refusal(request: Request) -> JSONResponse | None:
    """The refusal a visitor's POST meets ahead of its own reads: a foreign origin, then an unconfigured store."""
    if is_cross_origin(request):
        return _error(_CROSS_ORIGIN, 403, _CROSS_ORIGIN_CODE)
    return _store_off()


def _session_missing() -> JSONResponse:
    """The API doors' one refusal of a caller with no session on the chat they name."""
    return _error(_SESSION_MISSING, 401, _SESSION_MISSING_CODE)


async def _session(request: Request, settings: WebSettings, identity: str) -> SessionRegistration | JSONResponse:
    """The caller's session on the chat ``identity``, or the refusal.

    The registration that chat's cookie token stands for carries the conversation address to
    use. The refusal answers when there is no cookie for that chat, its value is not a minted
    token, nothing is registered for it, or it was minted on another web route — an invented or
    planted token is never adopted as a session. ``settings`` are the chat's.
    """
    token = session_token(request, settings, identity)
    if token is None:
        return _session_missing()
    return await _token_session(token, settings, identity)


async def _token_session(token: str, settings: WebSettings, identity: str) -> SessionRegistration | JSONResponse:
    """The session the minted ``token`` stands for on the chat ``identity``, or the refusal."""
    try:
        registration = await resolve_session(token, identity, settings)
    except SessionRecordError:
        # A stored record in any other shape fails loud in the decoder; the DOOR
        # re-mints: without this catch the raise escapes as a 500.
        # Value-free: nothing of the record (or the token) is logged.
        logger.warning("web chat door ignored a session: its stored record was refused")
        return _session_missing()
    if registration is None or not _serves(registration, identity):
        return _session_missing()
    return registration


def _named_identity(raw: Any) -> str | JSONResponse:
    """The chat a parsed body names, or the 422 refusing a body that names none."""
    body = _as_model(raw, IdentityBody)
    return body if isinstance(body, JSONResponse) else body.identity


async def _named_session(request: Request, settings: WebSettings, raw: Any) -> SessionRegistration | JSONResponse:
    """The caller's session on the chat a parsed body names, or the refusal.

    A body that names no chat is a 422, no session on the one it names a 401. ``settings`` are the
    installation's: the chat's own are read here, for a caller who brings a cookie of it.
    """
    identity = _named_identity(raw)
    if isinstance(identity, JSONResponse):
        return identity
    token = session_token(request, settings, identity)
    if token is None:
        return _session_missing()
    return await _token_session(token, await chat_settings(identity), identity)


def _serves(registration: SessionRegistration | None, identity: str) -> bool:
    """Whether this session may act on ``identity``.

    A session minted on another web route is refused exactly as a missing one is: a caller
    must not be able to tell a foreign session from no session, or the refusal itself would
    say which routes a stolen cookie is good for.
    """
    return registration is not None and registration.identity == identity


def _mount_base(request: Request, route_path: str) -> str:
    """This deployment's absolute mount prefix for the web channel.

    Read from the request path as sent by dropping this route's own relative tail: a ``/`` in
    a chat's name is still ``%2F`` there, so the tail has the route's own number of segments.
    The decoded path stands in where the server supplies no raw one. A remapped base
    is followed rather than the default assumed — the served page's asset URLs and the
    session cookie's ``Path`` both derive from it.
    """
    depth = len(route_path.strip("/").split("/"))
    raw_path = request.scope.get("raw_path")
    path = request.url.path if raw_path is None else raw_path.decode("ascii")
    return "/".join(path.split("/")[:-depth])


def _deployment_root(request_mount_base: str, served_mount_base: str) -> str:
    """The path this deployment is mounted under, ``""`` at the host's root.

    ``request_mount_base`` is the mount base as the request was sent (:func:`_mount_base`),
    ``served_mount_base`` the one the deployment itself serves the channel at.
    """
    return request_mount_base.removesuffix(served_mount_base)


async def _mint_session(
    response: Response, identity: str, settings: WebSettings, params: dict[str, str], mount_base: str
) -> None:
    """Register a fresh token/visitor-id pair for one web route and set the cookie.

    Carries the entry's link params. ``settings`` are the chat's. The registration lands first:
    a cookie whose token resolves to nothing is not a session.
    """
    token = mint_session_token()
    await register_session(token, mint_visitor_id(), identity, params)
    set_session_cookie(response, token, settings, mount_base, identity)


def _client_bucket(request: Request) -> str:
    """The accountable network client bucket for a request.

    The same value the public-route rate limiter derives, keyed on the network peer, never
    a resettable visitor id. It is what the turn cap and the entry-gate throttle hold
    accountable.
    """
    return client_bucket(request.client.host if request.client else None, request.headers.getlist(XFF_HEADER))
