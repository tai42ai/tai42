"""What every door Telegram posts updates to shares: the header's check, the bounded read, the plain ack."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from tai42_kit.net.request_body import RequestBodyTooLargeError, read_bounded_body

from tai42_channel_telegram.settings import telegram_settings

logger = logging.getLogger(__name__)

_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"  # noqa: S105 - the header's name; its value is the secret
# Bound what an unauthenticated route reads into memory — loud 413, never truncation.
_MAX_BODY_BYTES = 1 * 1024 * 1024


def verify_webhook_secret(request: Request) -> JSONResponse | None:
    """Authenticate the request by the webhook secret, FAILING CLOSED; ``None`` when it passes.

    A 500 when ``CHANNEL_TELEGRAM_WEBHOOK_SECRET`` is unset or empty; one constant 401 when the
    header is absent or wrong, so the answer never tells which.
    """
    secret = telegram_settings().webhook_secret
    configured = secret.get_secret_value() if secret else ""
    if not configured:
        logger.error("telegram webhook: CHANNEL_TELEGRAM_WEBHOOK_SECRET is unset or empty; failing closed")
        return JSONResponse({"error": "channel misconfigured"}, status_code=500)

    provided = request.headers.get(_SECRET_HEADER)
    # Hash both sides before the constant-time compare so an unequal-length raw
    # input can't leak the secret's length; sha256 fixes both at 32 bytes.
    if provided is None or not hmac.compare_digest(
        hashlib.sha256(provided.encode()).digest(),
        hashlib.sha256(configured.encode()).digest(),
    ):
        return JSONResponse({"error": "verification failed"}, status_code=401)
    return None


async def read_update(request: Request) -> dict[str, Any] | JSONResponse:
    """The update the bounded body holds, or the refusal to answer: 413 over the bound, 400 for no JSON object."""
    try:
        body = await read_bounded_body(request, _MAX_BODY_BYTES)
    except RequestBodyTooLargeError:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    try:
        update = json.loads(body)
    except ValueError:
        update = None
    if not isinstance(update, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    return update


def ignored() -> JSONResponse:
    """The 200 for an update nothing handles, so Telegram does not repeat it."""
    return JSONResponse({"data": {"status": "ignored"}}, status_code=200)
