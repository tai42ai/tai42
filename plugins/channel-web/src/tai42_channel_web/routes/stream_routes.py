"""The SSE stream door: open the visitor's own conversation feed (backlog then tail)."""

from __future__ import annotations

import logging

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from tai42_contract.app import DeclaredRouteMetadata, tai42_app

from tai42_channel_web.channel_door import CHANNEL_DOOR_NAME, CHANNEL_NAME
from tai42_channel_web.chat_settings import chat_settings
from tai42_channel_web.routes.dtos import _MAX_IDENTITY_CHARS, _clean_identity
from tai42_channel_web.routes.envelope import _NOSNIFF, _error
from tai42_channel_web.routes.limits import CHAT_RATE_LIMIT_BUDGET, CHAT_RATE_LIMIT_FAMILY
from tai42_channel_web.routes.session_access import (
    _session,
    _store_off,
)
from tai42_channel_web.stream import StreamLimitError, check_stream_admission, stream_transcript

tai42_app.channels.declare_door(CHANNEL_NAME, __name__)

logger = logging.getLogger(__name__)

_VISITOR_ID_HEADER = "X-Tai-Visitor-Id"
_KEEPALIVE_HEADER = "X-Tai-Keepalive-Seconds"


@tai42_app.http.custom_route(
    "/stream",
    door=CHANNEL_DOOR_NAME,
    methods=["GET"],
    summary="Stream the visitor's web conversation (backlog then live)",
    tags=["channels"],
    response_model=None,
    no_body_reason="SSE StreamingResponse: text/event-stream, no fixed body",
    success_media_types={"GET": ("text/event-stream",)},
    declared=DeclaredRouteMetadata(
        reload_gated=False,
        reads_body=False,
        error_statuses=(400, 401, 501, 503),
        success_status=200,
        rate_limit_family=CHAT_RATE_LIMIT_FAMILY,
        rate_limit_budget=CHAT_RATE_LIMIT_BUDGET,
    ),
)
async def web_stream(request: Request) -> Response:
    """Open the SSE feed of the session's own conversation.

    The transcript is keyed by ``(identity, visitor id)``, so a visitor only ever
    sees the conversation their own session addresses — and only on the web route
    their session was minted on, refused as a missing session otherwise. The response
    names the conversation it streams and the cadence a byte is promised at. An
    unconfigured store answers a plain 501+code up front rather than
    sending 200 + SSE headers and then dying mid-body, and an over-cap caller a plain
    503 that names which ceiling it hit — each open stream pins a dedicated Redis
    connection for its whole life.

    The caps are checked here but TAKEN by the generator: see
    ``check_stream_admission``.
    """
    off = _store_off()
    if off is not None:
        return off
    requested = request.query_params.get("identity")
    if requested is None:
        return _error("the 'identity' query parameter is required", 400)
    identity = _clean_identity(requested)
    if identity is None:
        return _error(
            "the 'identity' query parameter must be a non-blank, ':'-free web route identity "
            f"of at most {_MAX_IDENTITY_CHARS} characters",
            400,
        )
    settings = await chat_settings(identity)
    registration = await _session(request, settings, identity)
    if isinstance(registration, JSONResponse):
        return registration
    address = registration.visitor_id
    try:
        check_stream_admission(address, settings)
    except StreamLimitError as exc:
        logger.warning("web chat stream refused: %s", exc)
        return _error(exc.visitor_message, 503)
    # The stream ends when the visitor leaves, so a settings reload must not wait for it.
    tai42_app.lifecycle.exempt_current_request_from_drain()
    return StreamingResponse(
        stream_transcript(request, identity, address, settings),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            _VISITOR_ID_HEADER: address,
            _KEEPALIVE_HEADER: str(settings.keepalive_seconds),
            **_NOSNIFF,
        },
    )
