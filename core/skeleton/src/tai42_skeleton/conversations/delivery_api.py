"""Api-door delivery of a produced answer to the row's ``callback_url``.

POST it under an HMAC ``X-Tai-Signature``, retried with backoff under the
delivery lease, or — for a poll-only row that declares no callback — drive the
record terminal-readable for the poll door without a POST.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time

import httpx

from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

logger = logging.getLogger(__name__)

# Signed api-door callback header: ``HMAC-SHA256(callback_secret, raw_body)`` in hex.
_SIGNATURE_HEADER = "X-Tai-Signature"

# Signed api-door callback signature prefix: ``sha256=<hex digest>``.
_SIGNATURE_PREFIX = "sha256="


def _sign(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"{_SIGNATURE_PREFIX}{digest}"


def _backoff_seconds(settings: ConversationsSettings, attempt: int) -> float:
    """Exponential backoff for retry ``attempt`` (1-based).

    ``base * 2**(attempt-1)`` capped at the configured maximum.
    """
    raw = settings.delivery_backoff_base_seconds * (2 ** (attempt - 1))
    return min(raw, settings.delivery_backoff_max_seconds)


async def _deliver_api(
    store: ConversationRecordStore, record: ConversationRecord, token: str, settings: ConversationsSettings
) -> bool:
    """Drive one api record to its terminal state, under ``settings``, its route's.

    Returns ``False`` only where the record was found gone before its callback was POSTed or its
    poll-only answer turned readable.
    """
    if record.callback_url is None:
        return await _turn_readable(store, record, token, settings)
    route = await get_conversations_manager().get_route(record.route_name)
    if route is None or route.callback_secret is None:
        failed = await store.mark_failed(
            record.message_id,
            await store.bump_attempt(record.message_id),
            time.time(),
            token,
            sends=[],
            retention_ttl_seconds=settings.answer_retention_ttl_seconds,
        )
        logger.error(
            "conversations: api record %s cannot be delivered — route %r is gone or carries no callback secret "
            "(failed write returned %d)",
            record.message_id,
            record.route_name,
            failed.code,
        )
        return failed.code != -1

    # ``exclude_none`` omits the ``answer`` field entirely for a silent outcome and for an error
    # owed no line, so the callback body is ``{message_id, thread_id, status}`` with no answer key.
    body = record.answer_payload().model_dump_json(exclude_none=True).encode()
    signature = _sign(route.callback_secret, body)
    posted = False
    while True:
        attempt = await store.bump_attempt(record.message_id)
        if attempt == -1:
            _warn_forgotten(record)
            return posted
        posted = True
        status = await _post_callback(record.callback_url, body, signature, settings.delivery_callback_timeout_seconds)
        if status is not None and 200 <= status < 300:
            await _record_callback_delivered(store, record, attempt, token, settings)
            return True
        if attempt >= settings.delivery_max_attempts:
            failed = await store.mark_failed(
                record.message_id,
                attempt,
                time.time(),
                token,
                sends=[],
                retention_ttl_seconds=settings.answer_retention_ttl_seconds,
            )
            logger.error(
                "conversations: api callback for record %s to %s exhausted %d attempts (last status %s; failed write "
                "returned %d)",
                record.message_id,
                record.callback_url,
                attempt,
                status,
                failed.code,
            )
            return True
        backoff = _backoff_seconds(settings, attempt)
        # Extend the lease over the upcoming backoff, or a re-drive reclaims a record this
        # worker is still retrying.
        held = await store.claim_delivery(
            record.message_id, time.time(), token, backoff + settings.delivery_claim_lease_seconds
        )
        if held == -1:
            _warn_forgotten(record)
            return True
        if held != 1:
            # Lease lost: stop retrying rather than POST a second callback for a record
            # another worker now drives.
            logger.warning(
                "conversations: lost the delivery lease on record %s after attempt %d (claim returned %d); "
                "leaving the retry to the worker that holds it now",
                record.message_id,
                attempt,
                held,
            )
            return True
        await asyncio.sleep(backoff)


async def _record_callback_delivered(
    store: ConversationRecordStore,
    record: ConversationRecord,
    attempt: int,
    token: str,
    settings: ConversationsSettings,
) -> None:
    """Mark a record whose callback succeeded on ``attempt`` delivered; a write that changed nothing is one WARNING."""
    delivered = await store.mark_delivered(
        record.message_id, [], attempt, time.time(), token, retention_ttl_seconds=settings.answer_retention_ttl_seconds
    )
    if delivered == -1:
        logger.warning(
            "conversations: api record %s is gone, its thread was forgotten; its callback had succeeded",
            record.message_id,
        )
    elif delivered != 1:
        logger.warning(
            "conversations: api callback for record %s succeeded but the delivered write returned %d; "
            "the record's outcome stands as another writer left it",
            record.message_id,
            delivered,
        )


async def _turn_readable(
    store: ConversationRecordStore, record: ConversationRecord, token: str, settings: ConversationsSettings
) -> bool:
    """Mark a poll-only record delivered; ``False`` where it is gone."""
    # A poll-only api route declares no callback: its answer is served by the poll door
    # (GET /api/conversations/{route}/messages/{message_id}), so delivery is terminal the
    # moment the outcome is written — nothing is POSTed and no send attempt is spent.
    delivered = await store.mark_delivered(
        record.message_id,
        [],
        record.attempts,
        time.time(),
        token,
        retention_ttl_seconds=settings.answer_retention_ttl_seconds,
    )
    if delivered == -1:
        logger.warning(
            "conversations: api record %s is gone, its thread was forgotten; it is poll-only and its answer was "
            "not turned readable",
            record.message_id,
        )
    elif delivered != 1:
        logger.warning(
            "conversations: api record %s is poll-only; the delivered write returned %d; the record's "
            "outcome stands as another writer left it",
            record.message_id,
            delivered,
        )
    return delivered != -1


def _warn_forgotten(record: ConversationRecord) -> None:
    logger.warning(
        "conversations: api record %s is gone, its thread was forgotten; its callback is not posted from here on",
        record.message_id,
    )


async def _post_callback(url: str, body: bytes, signature: str, timeout_seconds: float) -> int | None:
    """POST the signed answer body, returning the HTTP status, or ``None`` when it never completed.

    A transport error or a timeout is a retryable non-2xx, logged not raised.

    ``timeout_seconds`` is a hard total-request deadline (validated below the delivery lease), not
    httpx's per-phase timeout, so a slow receiver cannot keep the POST in flight past the lease.
    """
    try:
        async with asyncio.timeout(timeout_seconds):
            async with httpx.AsyncClient(timeout=timeout_seconds, trust_env=False) as client:
                response = await client.post(
                    url,
                    content=body,
                    headers={"Content-Type": "application/json", _SIGNATURE_HEADER: signature},
                )
            return response.status_code
    except (httpx.HTTPError, TimeoutError):
        logger.warning("conversations: callback POST to %s failed or timed out; will retry", url)
        return None
