"""Plugin-owned correlation stores over kit's pooled ``RedisClient``.

Two correlation surfaces, each a contract :class:`~tai42_contract.channels.CorrelationStore`
so the shared inbound-answer ladder reads both through the same minimal port, plus the
Events-API delivery claim:

* ``channel:slack:corr:<ts>`` -> the :class:`Correlation` as JSON. Written after a successful
  ``chat.postMessage`` (the posted ``ts`` is the thread anchor every in-thread reply carries as
  ``thread_ts``). TTL = the question's remaining budget. ``slack_thread_correlation_store`` is the
  kit :class:`~tai42_kit.conversations.pending_reply.RedisCorrelationStore` over it — the Events door
  hands it to the ladder keyed by ``thread_ts``.
* ``channel:slack:form:<interaction_id>`` -> a JSON
  ``{callback_url, schema, question, timeout_at, on_mismatch, wording?, ...}`` record. Written BEFORE a ``form``
  question's ``chat.postMessage`` (reserve-before-send: released if the send fails),
  holding the state the interactivity door needs to open the modal.
  :class:`SlackFormCorrelationStore` is the port over it (projecting the record down to
  the three :class:`Correlation` fields the ladder needs — the interaction id IS the
  key), while the channel keeps the rich record through :func:`get_form_record` for the
  modal open and submission decode. TTL = the question's remaining budget; keyed by the
  interaction id.
* ``channel:slack:event:<event_id>`` -> ``"1"``. The Events API delivery claim
  (:func:`claim_event`) whose TTL outlives Slack's retry ladder; it is released when the
  processing raises, so the retry reprocesses the event.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from tai42_contract.app import tai42_app
from tai42_contract.channels import Correlation
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.conversations.inbound_claim import claim_inbound_delivery
from tai42_kit.conversations.pending_reply import (
    RedisCorrelationStore,
    reserve_pending_reply,
    set_pending_reply,
)

from tai42_channel_slack.settings import slack_redis_settings

if TYPE_CHECKING:
    from redis.asyncio import Redis

_DEDUPE_KEY = "channel:slack:event:{event_id}"
_FORM_KEY = "channel:slack:form:{key}"

# Outlives Slack's full retry ladder (immediate, ~1 min, ~5 min) with margin.
DEDUPE_TTL_SECONDS = 900


def _connect() -> AbstractAsyncContextManager[Redis]:
    """The plugin's pooled Redis connection for one step."""
    return tai42_app.clients.client_ctx(RedisClient, slack_redis_settings())


def _form_record_json(
    callback_url: str,
    schema: dict[str, Any] | None,
    question: str,
    timeout_at: datetime,
    on_mismatch: AnswerMismatchPolicy,
    *,
    data: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    reactions: dict[str, Any] | None = None,
    wording: dict[str, Any] | None = None,
) -> str:
    """The form record as stored; the optional parts are present only when given."""
    record: dict[str, Any] = {
        "callback_url": callback_url,
        "schema": schema,
        "question": question,
        "timeout_at": timeout_at.isoformat(),
        "on_mismatch": on_mismatch.value,
    }
    optional = {"data": data, "pages": pages, "reactions": reactions, "wording": wording}
    record.update({name: value for name, value in optional.items() if value is not None})
    return json.dumps(record)


class SlackFormCorrelationStore:
    """Satisfies :class:`~tai42_contract.channels.CorrelationStore` over the ``channel:slack:form:<id>`` keys.

    The modal-submission surface.

    The port projects the rich form record down to the three :class:`Correlation`
    fields the ladder needs (the interaction id IS the key). The channel keeps the rich
    record — ``schema``/``question`` — through :func:`get_form_record` for the modal
    open and submission decode; ``set_correlation`` writes a minimal record (used for
    conformance and by any port-only caller), while the rich deliver path uses
    :func:`store_form_record`.
    """

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        """Reserve ``key`` (the interaction id) for ``entry`` NX with a ``ttl_seconds`` expiry, minimally.

        The minimal record carries the ask's digression policy (``on_mismatch``) and per-send
        ``wording`` alongside the callback/budget, so :meth:`get_correlation` projects the same
        :class:`Correlation` fields the shared answer ladder reads as the rich deliver path does.
        """
        record = _form_record_json(
            entry.callback_url,
            None,
            "",
            entry.ttl_deadline,
            entry.on_mismatch,
            wording=entry.wording.model_dump(mode="json", exclude_none=True) if entry.wording is not None else None,
        )
        async with _connect() as redis:
            return await set_pending_reply(redis, _FORM_KEY.format(key=key), record, ttl_seconds=ttl_seconds)

    async def get_correlation(self, key: str) -> Correlation | None:
        """The pending form question's :class:`Correlation` under ``key``, or ``None``.

        Projects the rich record down to the port fields the ladder reads, carrying the ask's
        ``on_mismatch`` policy and per-send ``wording`` so a rejected modal submission honours the
        policy and the caller's refusal sentence.
        """
        record = await get_form_record(key)
        if record is None:
            return None
        raw_wording = record.get("wording")
        return Correlation(
            callback_url=record["callback_url"],
            interaction_id=key,
            ttl_deadline=datetime.fromisoformat(record["timeout_at"]),
            on_mismatch=AnswerMismatchPolicy(record["on_mismatch"]),
            wording=Wording.model_validate(raw_wording) if raw_wording is not None else None,
        )

    async def release_correlation(self, key: str) -> None:
        """Drop any form reservation under ``key``, idempotently."""
        await delete_form_record(key)


# Module-level singletons: the stores are stateless, so one instance of each serves the
# deliver and inbound paths (the channel hands the matching one to the shared ladder).
slack_thread_correlation_store = RedisCorrelationStore("channel:slack:corr:", _connect)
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

    The deliver path's front door onto the thread store's reserve. ``on_mismatch`` and ``wording``
    are the ask's digression policy and per-send catalogue copied from the ``ChannelDelivery``, so
    the shared answer ladder reads them off this record on a threaded reply. A spent budget raises
    ``ChannelDeliveryError``; a ``ts`` already held raises
    :class:`~tai42_kit.conversations.pending_reply.PendingReplyExistsError`.
    """
    entry = Correlation(
        callback_url=callback_url,
        interaction_id=interaction_id,
        ttl_deadline=timeout_at,
        on_mismatch=on_mismatch,
        wording=wording,
    )
    await slack_thread_correlation_store.reserve(ts, entry)


async def store_form_record(
    interaction_id: str,
    callback_url: str,
    schema: dict[str, Any],
    question: str,
    timeout_at: datetime,
    data: dict[str, Any] | None = None,
    pages: list[dict[str, Any]] | None = None,
    reactions: dict[str, Any] | None = None,
    wording: dict[str, Any] | None = None,
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
) -> None:
    """Reserve the form's rich state before its message is sent, TTL = budget.

    ``data`` (``{values, options}``), ``pages`` (layout + display + review) and ``reactions``
    (the reaction triggers) are the per-send enrichment the modal is built from AT CLICK TIME
    (a modal opens on the button tap, not at delivery) and read again on each reacting /
    conditional re-render and the submitted check, so they ride the record; ``None``/absent
    renders the plain modal. ``wording`` (the per-send catalogue dump) is the form chrome the
    click-time open and every re-render read off the record — the modal's ``title``, ``submit``,
    ``close``, review line and per-field placeholders — and the refusal sentence the rejected
    modal submission draws; ``on_mismatch`` is the ask's digression policy the shared answer ladder
    reads through the form store's :meth:`SlackFormCorrelationStore.get_correlation`. A spent budget
    raises ``ChannelDeliveryError``; a record already held for the interaction raises
    :class:`~tai42_kit.conversations.pending_reply.PendingReplyExistsError`.
    """
    record = _form_record_json(
        callback_url,
        schema,
        question,
        timeout_at,
        on_mismatch,
        data=data,
        pages=pages,
        reactions=reactions,
        wording=wording,
    )
    async with _connect() as redis:
        await reserve_pending_reply(redis, _FORM_KEY.format(key=interaction_id), record, deadline=timeout_at)


async def get_form_record(interaction_id: str) -> dict[str, Any] | None:
    """The pending form's record, or ``None`` when unknown/expired (the button outlived its question).

    The record is ``{callback_url, schema, question, timeout_at, on_mismatch, data?, pages?,
    reactions?, wording?}``. The adapter-private rich read the modal open, re-render and
    submission decode use, distinct from the port's projection.
    """
    async with _connect() as redis:
        raw = cast("str | None", await redis.get(_FORM_KEY.format(key=interaction_id)))
    return json.loads(raw) if raw is not None else None


async def delete_form_record(interaction_id: str) -> None:
    """Drop a form record once its submission is terminally settled (forwarded or the ticket is gone)."""
    async with _connect() as redis:
        await redis.delete(_FORM_KEY.format(key=interaction_id))


def claim_event(key: str) -> AbstractAsyncContextManager[bool]:
    """Claim one Events API delivery (or one of its files) under ``key`` for :data:`DEDUPE_TTL_SECONDS`.

    Yields False when another delivery holds it (already processed or in flight): the caller acks
    without reprocessing. A body that raises releases the claim so Slack's retry reprocesses
    (:func:`~tai42_kit.conversations.inbound_claim.claim_inbound_delivery`).
    """
    return claim_inbound_delivery(_connect, _DEDUPE_KEY.format(event_id=key), ttl_seconds=DEDUPE_TTL_SECONDS)
