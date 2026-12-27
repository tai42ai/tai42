"""The request/response envelope the ticketed callback POST doors share.

The answer callback door and the mid-form reaction door both take a POST through
:func:`callback_post`, which reads its body once (:func:`callback_post_size_guard`, capped on the
query string and the body bytes alike), and answer through :func:`callback_json`.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.net.request_body import RequestBodyTooLargeError, read_bounded_body

from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore

from .pages import _BASE_HEADERS

__all__ = ["callback_json", "callback_post", "callback_post_size_guard"]

# The parent package's own object, captured at import time: a later ``from ... import`` reads the
# parent attribute, stale mid-reload. The seam symbols are read through it at call time.
_pkg = sys.modules["tai42_skeleton.routers.interactions"]


def callback_json(payload: dict, status_code: int) -> JSONResponse:
    """A callback door's JSON reply, carrying the doors' base response headers."""
    return JSONResponse(payload, status_code=status_code, headers=dict(_BASE_HEADERS))


async def callback_post_size_guard(request: Request, settings: InteractionsSettings) -> Response | bytes:
    """Enforce ``callback_max_body_bytes`` on BOTH the raw query string and the actual body bytes.

    The confirm-flow answer rides the URL, so both are capped. Return the 413 response
    when either exceeds the cap, else the bounded body bytes — the one read of the body.
    """
    if len(request.url.query.encode()) > settings.callback_max_body_bytes:
        return callback_json({"error": "payload too large"}, 413)
    try:
        return await read_bounded_body(request, settings.callback_max_body_bytes)
    except RequestBodyTooLargeError:
        return callback_json({"error": "payload too large"}, 413)


async def callback_post(
    request: Request,
    settings: InteractionsSettings,
    act: Callable[[Request, Any, InteractionStore, InteractionsSettings, bytes], Awaitable[Response]],
) -> Response:
    """Answer a ticketed POST with ``act``, given the store's client and the body bytes the size guard read.

    The size guard runs before the store is looked at and an unconfigured store is the doors' own
    uniform 404, so this public route tells an outsider nothing of whether the store is configured.
    """
    raw = await callback_post_size_guard(request, settings)
    if isinstance(raw, Response):
        return raw
    if not _pkg.interactions_store_configured():
        return callback_json({"error": "not found"}, 404)
    async with _pkg.client_ctx(RedisClient, settings.redis) as r:
        return await act(request, r, InteractionStore(settings.key_prefix), settings, raw)
