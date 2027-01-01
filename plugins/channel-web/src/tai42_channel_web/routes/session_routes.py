"""The session-rotation door: mint a fresh session for one web route."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import DeclaredRouteMetadata, tai42_app

from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.routes.door_body import door_body
from tai42_channel_web.routes.dtos import RotateBody, SessionRotatedResponse
from tai42_channel_web.routes.entry_admission import _ENTRY_REFUSED_CODE, _ENTRY_REFUSED_MESSAGE, _entry_gate_outcome
from tai42_channel_web.routes.envelope import _error, _ok
from tai42_channel_web.routes.limits import CHAT_RATE_LIMIT_BUDGET, CHAT_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.session_access import (
    _mint_session,
    _mount_base,
)
from tai42_channel_web.session import session_token
from tai42_channel_web.store.registrations import drop_session

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)


@tai42_app.http.custom_route(
    "/session/rotate",
    door=CHANNEL_DOOR_NAME,
    methods=["POST"],
    summary="Start a fresh web chat visitor session",
    tags=["channels"],
    response_model=SessionRotatedResponse,
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=True,
        error_statuses=(400, 403, 413, 422, 501),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_session_rotate(request: Request) -> Response:
    """Mint a fresh session for one web route and set it as the visitor's cookie of that chat.

    The body names the route, because a session is bound to one and this door mints
    without reading a URL: the fresh session serves that route and no other. It is not
    a credential check — anyone may open the chat page of any route and be minted a
    session there — so no session is required to rotate, exactly as before.

    That chat's old registration is DELETED, and no other chat's, so the token that reached this door can never
    address the old conversation again. The new visitor id holds no transcript, so
    the conversation starts empty on the next message; the old transcript is
    untouched and ages out on its own TTL.
    """
    body = await door_body(request, RotateBody)
    if isinstance(body, Response):
        return body
    # A rotation mints a session, so a gated identity gates it too — same throttle then
    # code check as the page refusal. An ungated identity ignores the code.
    if await _entry_gate_outcome(request, body.identity, body.entry_code) is not None:
        return _error(_ENTRY_REFUSED_MESSAGE, 403, _ENTRY_REFUSED_CODE)
    settings = await chat_settings(body.identity)
    token = session_token(request, settings, body.identity)
    if token is not None:
        await drop_session(token)
    response = _ok({"status": "rotated"})
    # A rotation mints a CLEAN registration: it carries no link params (README pin).
    await _mint_session(response, body.identity, settings, {}, _mount_base(request, "/session/rotate"))
    return response
