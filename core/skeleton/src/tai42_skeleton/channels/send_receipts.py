"""Tier 2 of the send-outcome monitoring layer: delivered-vs-accepted receipts reaching the originating trace.

An out-of-band ``notify_user`` send on a named channel returns the provider message ids
the medium ACCEPTED — but whether the medium later DELIVERED it arrives out of band, on
the channel's delivery-status webhook, long after the originating trace has closed. This
module carries that one hop:

- :func:`index_send` writes a TTL'd ``provider_message_id -> {trace_id, span_id}``
  entry at the send seam when a trace is ambient, on the interactions Redis (the store
  the send surface already uses), scoped by the interactions ``key_prefix`` for
  per-deployment isolation exactly as the notifications sink is. The trace index covers
  every ``notify_user`` send.
- :func:`record_send_receipt` resolves an id through this index and, on a hit, emits a
  ``delivery_receipt`` monitoring event onto the recorded trace/span with an EXPLICIT
  ``TraceContext`` — never an ambient emit, since the webhook runs in a detached context
  with no active trace. It returns whether the id was a known send, so the webhook
  keeps its genuinely-unknown-id log only on a miss.

Every send that belongs to a conversation is in its conversation record, which settles on
the channel's receipt through ``record_delivery_status``; for a recorded ``notify_user`` send
that call also posts the trace receipt here. A receipt for a send outside any conversation
finds no record (``record_delivery_status`` raises ``LookupError``) and reaches the trace
through the channel's fallback call to :func:`record_send_receipt`.

Send-outcome queries are deliberately TWO surfaces: the trace answers accepted-vs-delivered
for a ``notify_user`` send (send span + ``delivery_receipt`` in one trace), and the
conversation record answers it for every send of a conversation. Never unify them at read
time — federating the two stores costs a slow first fetch and cross-store pagination.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from tai42_contract.conversations import DeliveryReceipt
from tai42_contract.monitoring import MonitoringLevel, TraceContext
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.redis_text import redis_text

from tai42_skeleton.channels.settings import channels_settings
from tai42_skeleton.interactions.settings import interactions_settings, interactions_store_configured
from tai42_skeleton.monitoring import get_monitoring
from tai42_skeleton.utils.redis_typing import awaited

logger = logging.getLogger(__name__)

# The index's suffix within the shared interactions key namespace:
# ``{key_prefix}send-receipt:{channel}:{provider_message_id}``. The channel is a
# registered ``:``-free identifier (the qualifier), so the provider id sits LAST and
# may carry ``:`` of its own without bleeding across a segment boundary.
_INDEX_SUFFIX = "send-receipt:"

# The monitoring event name a resolved out-of-band receipt posts onto the originating trace.
_RECEIPT_EVENT_NAME = "delivery_receipt"


def _index_key(key_prefix: str, channel: str, provider_message_id: str) -> str:
    return f"{key_prefix}{_INDEX_SUFFIX}{channel}:{provider_message_id}"


async def index_send(channel: str, provider_message_ids: list[str], *, trace_id: str, span_id: str) -> None:
    """Map each accepted provider message id of an out-of-band send to its originating ``{trace_id, span_id}``, TTL'd.

    So a later out-of-band delivery receipt for that id can be posted back onto the originating trace.

    A no-op when the id list is empty (a channel that exposes no correlatable id) or the
    interactions store is unconfigured. The TTL is the receipt-relevance window
    (``CHANNELS_SEND_RECEIPT_INDEX_TTL_SECONDS``): long enough for a delayed carrier
    receipt, bounded so the index cannot accumulate.
    """
    if not provider_message_ids or not interactions_store_configured():
        return
    key_prefix = interactions_settings().key_prefix
    ttl = channels_settings().send_receipt_index_ttl_seconds
    payload = json.dumps({"trace_id": trace_id, "span_id": span_id})
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        for provider_message_id in provider_message_ids:
            await awaited(r.set(_index_key(key_prefix, channel, provider_message_id), payload, ex=ttl))


async def record_send_receipt(
    channel: str, provider_message_id: str, receipt: DeliveryReceipt, *, errors: Any = None
) -> bool:
    """Post an out-of-band delivery receipt for a ``notify_user`` send back onto its originating trace.

    Resolves ``provider_message_id`` through the send-receipt index; on a hit, emits a
    ``delivery_receipt`` event into the recorded trace, nested under the send span, with an
    EXPLICIT ``TraceContext`` (the webhook context is detached — an ambient emit would
    attach to nothing) — level ``ERROR`` for a FAILED receipt, default otherwise. The
    ``input`` carries the provider id, the receipt status, and any provider ``errors``.

    Returns ``True`` when the id was a known send (event emitted), ``False`` when it
    is not — the caller (the webhook) keeps its genuinely-unknown-id log only on a miss. A
    no-op returning ``False`` when the interactions store is unconfigured. Fail-safe
    end to end: the index READ is caught-and-logged and resolves to a benign miss
    (``False``) on any monitoring-store outage — this seam runs in the webhook's
    ``except LookupError`` fallback, so a raised Redis error would 500 an otherwise-healthy
    delivery-status webhook and break receipt ingestion — and the event WRITE is fail-safe by
    the writer's own contract (``create_event`` catches and logs its own backend errors).
    """
    if not interactions_store_configured():
        return False
    try:
        async with client_ctx(RedisClient, interactions_settings().redis) as r:
            raw = await awaited(r.get(_index_key(interactions_settings().key_prefix, channel, provider_message_id)))
    except Exception:
        # A monitoring-store (interactions Redis) outage must never break receipt ingestion:
        # this resolves in the webhook's ``except LookupError`` fallback, so a raised error
        # would 500 the delivery-status webhook. Log and treat the id as an unknown send
        # (a benign miss) — the receipt correlation is lost, the webhook is not.
        logger.warning(
            "send-receipt index read failed for %s on channel %r; treating as a miss",
            provider_message_id,
            channel,
        )
        return False
    if raw is None:
        return False
    entry = json.loads(redis_text(raw))
    failed = receipt is DeliveryReceipt.FAILED
    get_monitoring().writer.create_event(
        name=_RECEIPT_EVENT_NAME,
        level=MonitoringLevel.ERROR if failed else MonitoringLevel.DEFAULT,
        trace_context=TraceContext(trace_id=entry["trace_id"], parent_span_id=entry.get("span_id")),
        input_={"provider_message_id": provider_message_id, "status": receipt.value, "errors": errors},
    )
    if failed:
        logger.info("send %s on channel %r reported FAILED by the provider", provider_message_id, channel)
    return True


__all__ = ["index_send", "record_send_receipt"]
