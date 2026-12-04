"""Plugin-owned correlation stores over kit's pooled ``RedisClient``.

Two correlation surfaces, each a contract :class:`~tai42_contract.channels.CorrelationStore`
so the shared inbound-answer ladder reads both through the same minimal port, plus the
Events-API delivery guard:

* ``channel:slack:corr:<ts>`` -> the shared correlation record
  (``tai42_kit.conversations.correlation_record``). Written after a successful
  ``chat.postMessage`` (the posted ``ts`` is the thread anchor every in-thread reply carries
  as ``thread_ts``). TTL = the question's remaining budget.
  :class:`SlackThreadCorrelationStore` is the port over it — the Events door hands it to the
  ladder keyed by ``thread_ts``.
* ``channel:slack:form:<interaction_id>`` -> the shared correlation record with the modal's
  ``schema``, ``question`` and per-send ``data``/``pages``/``reactions`` beside it. Written
  BEFORE a ``form`` question's ``chat.postMessage`` (reserve-before-send: released if the
  send fails), holding the state the interactivity door needs to open the modal.
  :class:`SlackFormCorrelationStore` is the port over its correlation part, while the channel
  reads the whole record through :func:`get_form_record` for the modal open and submission
  decode. TTL = the question's remaining budget; keyed by the interaction id.
* ``channel:slack:event:<event_id>`` -> the kit's inbound-delivery guard
  (``tai42_kit.conversations.inbound_delivery``): a lease while the event is handled, ``done``
  for ``dedupe_ttl`` once it was. A handler that fails releases the lease, so Slack's retry
  reprocesses the event. A per-file notice is guarded the same way under ``<event_id>-<index>``.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, cast

from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError, Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.clients.impl.redis import KitAsyncRedis, RedisClient
from tai42_kit.conversations.correlation_record import (
    correlation_lifetime_seconds,
    encode_correlation_record,
    read_correlation_record,
    reserve_correlation_record,
)
from tai42_kit.conversations.inbound_delivery import (
    DeliveryClaim,
    claim_inbound_delivery,
    settle_inbound_delivery,
)

from tai42_channel_slack.settings import SlackRedisSettings, slack_redis_settings, slack_settings

_CORR_KEY = "channel:slack:corr:{key}"
_DEDUPE_KEY = "channel:slack:event:{event_id}"
_FORM_KEY = "channel:slack:form:{key}"


def _redis_settings() -> SlackRedisSettings:
    """The correlation-store connection, raising a clear config error when unset."""
    settings = slack_redis_settings()
    if not settings.redis_url:
        raise ValueError("Slack channel correlation store is not configured: set CHANNEL_SLACK_REDIS_URL.")
    return settings


class SlackThreadCorrelationStore:
    """Satisfies :class:`~tai42_contract.channels.CorrelationStore` over the ``channel:slack:corr:<ts>`` keys.

    The thread-reply correlation surface.
    """

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        """Reserve ``key`` (the thread ``ts``) for ``entry`` NX with a ``ttl_seconds`` expiry.

        A ``ts`` is unique per posted message, so the NX just makes the one-pending guarantee
        explicit.
        """
        async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
            return await reserve_correlation_record(redis, _CORR_KEY.format(key=key), entry, ttl_seconds=ttl_seconds)

    async def get_correlation(self, key: str) -> Correlation | None:
        """The pending question's record under ``key``, or ``None`` — a non-destructive peek to forward from."""
        async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
            return await read_correlation_record(redis, _CORR_KEY.format(key=key))

    async def release_correlation(self, key: str) -> None:
        """Drop any reservation under ``key``, idempotently (a no-op when free)."""
        async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
            await redis.delete(_CORR_KEY.format(key=key))


class SlackFormCorrelationStore:
    """Satisfies :class:`~tai42_contract.channels.CorrelationStore` over the ``channel:slack:form:<id>`` keys.

    The modal-submission surface.

    The form record is the shared correlation record with the modal's own state beside it
    (``schema``/``question`` and the per-send enrichment); the port reads and writes the
    correlation part, while the channel reads the whole record through :func:`get_form_record`
    for the modal open and submission decode. ``set_correlation`` writes a minimal record (used
    for conformance and by any port-only caller), while the rich deliver path uses
    :func:`store_form_record`.
    """

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        """Reserve ``key`` (the interaction id) for ``entry`` NX with a ``ttl_seconds`` expiry, minimally."""
        async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
            return await reserve_correlation_record(
                redis,
                _FORM_KEY.format(key=key),
                entry,
                ttl_seconds=ttl_seconds,
                extras={"schema": None, "question": ""},
            )

    async def get_correlation(self, key: str) -> Correlation | None:
        """The pending form question's :class:`Correlation` under ``key``, or ``None``."""
        async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
            return await read_correlation_record(redis, _FORM_KEY.format(key=key))

    async def release_correlation(self, key: str) -> None:
        """Drop any form reservation under ``key``, idempotently."""
        await delete_form_record(key)


# Module-level singletons: the stores are stateless, so one instance of each serves the
# deliver and inbound paths (the channel hands the matching one to the shared ladder).
slack_thread_correlation_store = SlackThreadCorrelationStore()
slack_form_correlation_store = SlackFormCorrelationStore()


async def store_correlation(
    ts: str,
    callback_url: str,
    interaction_id: str,
    timeout_at: datetime,
    *,
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
    wording: Wording | None = None,
) -> None:
    """Map the posted message's ``ts`` to its :class:`Correlation` record, TTL = budget.

    The deliver path's front door onto :meth:`SlackThreadCorrelationStore.set_correlation`.
    ``on_mismatch`` and ``wording`` are the ask's digression policy and per-send catalogue copied
    from the ``ChannelDelivery``, so the shared answer ladder reads them off this record on a
    threaded reply. Raises :class:`ChannelDeliveryError` when the budget is already spent (nothing
    written) or when the ``ts`` is already held by another pending ask (the held record kept).
    """
    ttl = correlation_lifetime_seconds(timeout_at)
    entry = Correlation(
        callback_url=callback_url,
        interaction_id=interaction_id,
        ttl_deadline=timeout_at,
        on_mismatch=on_mismatch,
        wording=wording,
    )
    if not await slack_thread_correlation_store.set_correlation(ts, entry, ttl_seconds=ttl):
        raise ChannelDeliveryError(
            f"question {interaction_id} was posted (ts={ts}) but its thread is already held by another "
            "pending ask; the reply cannot be routed"
        )


async def store_form_record(
    interaction_id: str,
    callback_url: str,
    schema: dict[str, Any],
    question: str,
    timeout_at: datetime,
    data: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    reactions: dict[str, Any] | None = None,
    wording: Wording | None = None,
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
) -> None:
    """Reserve the form's rich state before its message is sent, TTL = budget.

    ``data`` (``{values, options}``), ``pages`` (layout + display + review) and ``reactions``
    (the reaction triggers) are the per-send enrichment the modal is built from AT CLICK TIME
    (a modal opens on the button tap, not at delivery) and read again on each reacting /
    conditional re-render and the submitted check, so they ride the record; ``None``/absent
    renders the plain modal. ``wording`` (the per-send catalogue) is the form chrome the
    click-time open and every re-render read off the record — the modal's ``title``, ``submit``,
    ``close``, review line and per-field placeholders — and the refusal sentence the rejected
    modal submission draws; ``on_mismatch`` is the ask's digression policy the shared answer ladder
    reads through the form store's :meth:`SlackFormCorrelationStore.get_correlation`. Raises
    :class:`ChannelDeliveryError` when the budget is already spent — never a non-positive-TTL write.
    """
    ttl = correlation_lifetime_seconds(timeout_at)
    entry = Correlation(
        callback_url=callback_url,
        interaction_id=interaction_id,
        ttl_deadline=timeout_at,
        on_mismatch=on_mismatch,
        wording=wording,
    )
    extras: dict[str, Any] = {"schema": schema, "question": question}
    if data is not None:
        extras["data"] = data
    if pages is not None:
        extras["pages"] = pages
    if reactions is not None:
        extras["reactions"] = reactions
    record = encode_correlation_record(entry, extras)
    async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
        await redis.set(_FORM_KEY.format(key=interaction_id), record, ex=ttl)


async def get_form_record(interaction_id: str) -> dict[str, Any] | None:
    """The pending form's record, or ``None`` when unknown/expired (the button outlived its question).

    The record is the shared correlation record's fields with ``schema``, ``question`` and any
    ``data``/``pages``/``reactions`` beside them. The adapter-private rich read the modal open, re-render and
    submission decode use, distinct from the port's projection.
    """
    async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
        raw = cast("str | None", await redis.get(_FORM_KEY.format(key=interaction_id)))
    return json.loads(raw) if raw is not None else None


async def delete_form_record(interaction_id: str) -> None:
    """Drop a form record once its submission is terminally settled (forwarded or the ticket is gone)."""
    async with tai42_app.clients.client_ctx(RedisClient, _redis_settings()) as redis:
        await redis.delete(_FORM_KEY.format(key=interaction_id))


def _open_redis() -> AbstractAsyncContextManager[KitAsyncRedis]:
    """A pooled client on the correlation store."""
    return tai42_app.clients.client_ctx(RedisClient, _redis_settings())


async def claim_delivery(delivery_id: str) -> DeliveryClaim | None:
    """Lease ``delivery_id`` (an event id, or an event's per-file key) before handling it.

    ``None`` = already handled; ``DeliveryInFlightError`` = another delivery is handling it now.
    """
    async with _open_redis() as redis:
        return await claim_inbound_delivery(redis, _DEDUPE_KEY.format(event_id=delivery_id))


def settle_delivery(claim: DeliveryClaim) -> AbstractAsyncContextManager[None]:
    """Mark ``claim`` handled for ``dedupe_ttl`` when the block returns; release it when the block raises."""
    return settle_inbound_delivery(_open_redis, claim, window_seconds=slack_settings().dedupe_ttl)
