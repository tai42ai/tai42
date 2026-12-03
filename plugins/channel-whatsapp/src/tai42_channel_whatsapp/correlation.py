"""Pending-question correlation store (plugin-owned Redis), the inbound claim, and the per-pair markers.

A WhatsApp reply carries no thread, so the only correlation key is the pair
(<phone_number_id>, <wa_id>). AT MOST ONE pending question per pair — an atomic
set-if-absent reservation; a second concurrent question is refused loudly with
``PendingReplyExistsError``. The value holds the ``callback_url`` and deadline;
the key TTL is the remaining answer budget, so an expired question cannot capture
a later reply.

The record is read NON-DESTRUCTIVELY: ``peek_pending`` returns the rich record
without claiming it, and the shared ladder (through the ``CorrelationStore``
port's ``get_correlation``/``release_correlation``) decides when the reservation
is released — a kept rejection leaves the record untouched, and only a terminal
outcome deletes it. ``bump_rejections`` increments the re-ask counter in place on
the still-held record. Exclusivity lives entirely on the reservation. When the
platform takes a delivered question down, ``release_pending_for`` drops the pair's
record atomically ONLY while it is still held for that question's interaction id, so a
newer ask's hold on the same pair is never released.

A select ask also carries its ``options`` and ``interaction_id`` so an inbound
interactive tap (whose id is ``{interaction_id}:{index}``) maps back to the exact
option text under the exact ask it was sent for.

Each inbound message is claimed by its ``wamid`` before anything is done with it
(:func:`claim_inbound`), so a redelivered or overlapping webhook does nothing twice; the
claim is dropped when the processing raises, so Meta's redelivery processes it again.

A KNOWN-CONTACT marker records that a ``(phone_number_id, wa_id)`` pair sent an
inbound message within a rolling window (TTL refreshed per inbound); the
template-send recipient policy reads it to admit a pair the operator has not
allowlisted but who opened the conversation window.

A REPLY-WINDOW key per ``(phone_number_id, wa_id)`` pair holds the close time of Meta's 24-hour
customer service window (the participant's latest message time + 24 hours, in epoch
milliseconds) and expires at that instant; it is the kit's shared reply-window store, advanced
on every participant message and never moved back.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, cast

from tai42_contract.channels import Correlation, ReplyWindow
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.conversations.inbound_claim import claim_inbound_delivery
from tai42_kit.conversations.pending_reply import (
    release_pending_reply_for,
    reserve_pending_reply,
    seconds_until,
    set_pending_reply,
)
from tai42_kit.conversations.reply_window import advance_reply_window, read_reply_window

from tai42_channel_whatsapp.redis_connection import whatsapp_redis
from tai42_channel_whatsapp.settings import whatsapp_settings

# Meta's customer service window: a free-form message is allowed for 24 hours after the
# participant's latest message. A vendor rule, so not an operator setting.
_REPLY_WINDOW_SECONDS: Final = 86_400


@dataclass(frozen=True)
class PendingQuestion:
    """The pending question reserved for one ``(phone_number_id, wa_id)`` pair."""

    callback_url: str
    timeout_at: datetime
    # A select ask carries its option list and interaction id so an interactive
    # tap (id ``{interaction_id}:{index}``) resolves to the exact option text
    # under the exact ask; a text ask leaves both None.
    options: list[str] | None = None
    interaction_id: str | None = None
    # A form ask carries its answer schema so an inbound Flow response (nfm_reply)
    # is coerced to the schema's types before it is forwarded; non-form asks None.
    schema: dict[str, Any] | None = None
    # A form ask carries its question text so a door-rejected answer can be re-asked
    # with a fresh Flow whose body repeats the question; non-form asks None.
    question: str | None = None
    # A form ask also carries the per-send inputs the original send built its Flow from
    # — the step layout, the prefilled values, and the per-send option lists (the plain
    # JSON the send resolved) — so a door-rejection re-send reproduces the SAME Flow and
    # prefill without re-deriving them; all None for a non-form ask.
    form_pages: list[dict[str, Any]] | None = None
    form_values: dict[str, Any] | None = None
    form_options: dict[str, list[dict[str, Any]]] | None = None
    # Door-400 rejections already recovered by re-sending a fresh Flow. Bounds the
    # re-send loop (see the inbound handler's cap); starts at 0.
    rejections: int = 0
    # A form ask also carries the reverse of its schema-key → completion-payload-key map —
    # each completion-payload key (the field's human-readable label) back to its schema key —
    # so the inbound nfm_reply decode (keyed by those payload keys, as Meta relays them) maps
    # every answer key back to the schema key before coercion; all None for a non-form ask.
    form_names: dict[str, str] | None = None
    # A REACTING form ask carries its reaction triggers (field_changed/page_advanced/submitted/
    # choices) so a door-rejection re-send reproduces the SAME endpoint-driven Flow (the reacting
    # shape folds into the published-Flow cache key); None for a static form or non-form ask.
    form_reactions: dict[str, Any] | None = None
    # The ask's digression policy the shared answer ladder reads at a 400 rejection — ``"retry"``
    # (keep + notify) or ``"bridge"`` (keep + bridge the reply, no notice), carried from the
    # ``ChannelDelivery`` the channel delivered so the ladder honours it off the stored record.
    on_mismatch: str = AnswerMismatchPolicy.RETRY.value
    # The whole per-send ``wording`` catalogue (a ``Wording`` model dump) carried from the
    # ``ChannelDelivery`` the channel delivered, so a door-rejection re-send reproduces every
    # per-send text (the form's open button, title and submit label) and the shared answer ladder
    # draws the caller's refusal sentence (``wording.answer.rejected``); None when the ask carried
    # no wording.
    wording: dict[str, Any] | None = None


def correlation_key(phone_number_id: str, wa_id: str) -> str:
    """Return the opaque correlation key for a ``(phone_number_id, wa_id)`` pair — the contract store's ``key``.

    WhatsApp replies carry no thread, so the pair is the key.
    """
    return f"{phone_number_id}:{wa_id}"


def _pending_key(key: str) -> str:
    """The Redis key of the pending record under the opaque correlation ``key``."""
    return f"channel:whatsapp:pending:{key}"


def _seen_key(wamid: str) -> str:
    return f"channel:whatsapp:seen:{wamid}"


def _contact_key(phone_number_id: str, wa_id: str) -> str:
    return f"channel:whatsapp:known-contact:{phone_number_id}:{wa_id}"


def _reply_window_key(phone_number_id: str, wa_id: str) -> str:
    return f"channel:whatsapp:reply-window:{phone_number_id}:{wa_id}"


def _encode_pending(question: PendingQuestion) -> str:
    return json.dumps(
        {
            "callback_url": question.callback_url,
            "timeout_at": question.timeout_at.isoformat(),
            "options": question.options,
            "interaction_id": question.interaction_id,
            "schema": question.schema,
            "question": question.question,
            "form_pages": question.form_pages,
            "form_values": question.form_values,
            "form_options": question.form_options,
            "form_names": question.form_names,
            "form_reactions": question.form_reactions,
            "on_mismatch": question.on_mismatch,
            "wording": question.wording,
            "rejections": question.rejections,
        }
    )


def _decode_pending(raw: str | bytes) -> PendingQuestion:
    data = json.loads(raw)
    return PendingQuestion(
        callback_url=data["callback_url"],
        timeout_at=datetime.fromisoformat(data["timeout_at"]),
        options=data.get("options"),
        interaction_id=data.get("interaction_id"),
        schema=data.get("schema"),
        question=data["question"],
        form_pages=data.get("form_pages"),
        form_values=data.get("form_values"),
        form_options=data.get("form_options"),
        form_names=data.get("form_names"),
        form_reactions=data.get("form_reactions"),
        on_mismatch=data.get("on_mismatch", AnswerMismatchPolicy.RETRY.value),
        wording=data.get("wording"),
        rejections=data["rejections"],
    )


async def _read_pending(key: str) -> PendingQuestion | None:
    """The pending record under the opaque correlation ``key``, read without claiming it; ``None`` when free."""
    async with whatsapp_redis() as redis:
        raw = cast("str | bytes | None", await redis.get(_pending_key(key)))
    return None if raw is None else _decode_pending(raw)


async def reserve_pending(
    phone_number_id: str,
    wa_id: str,
    callback_url: str,
    timeout_at: datetime,
    options: list[str] | None = None,
    interaction_id: str | None = None,
    schema: dict[str, Any] | None = None,
    question: str | None = None,
    form_pages: list[dict[str, Any]] | None = None,
    form_values: dict[str, Any] | None = None,
    form_options: dict[str, list[dict[str, Any]]] | None = None,
    form_names: dict[str, str] | None = None,
    form_reactions: dict[str, Any] | None = None,
    on_mismatch: AnswerMismatchPolicy = AnswerMismatchPolicy.RETRY,
    wording: Wording | None = None,
) -> None:
    """Atomically reserve the pair for one question until ``timeout_at``.

    A spent deadline raises ``ChannelDeliveryError``; a pair already holding a question raises
    ``PendingReplyExistsError``.
    """
    value = _encode_pending(
        PendingQuestion(
            callback_url=callback_url,
            timeout_at=timeout_at,
            options=options,
            interaction_id=interaction_id,
            schema=schema,
            question=question,
            form_pages=form_pages,
            form_values=form_values,
            form_options=form_options,
            form_names=form_names,
            form_reactions=form_reactions,
            on_mismatch=on_mismatch.value,
            wording=wording.model_dump(mode="json") if wording is not None else None,
        )
    )
    key = _pending_key(correlation_key(phone_number_id, wa_id))
    async with whatsapp_redis() as redis:
        await reserve_pending_reply(redis, key, value, deadline=timeout_at)


async def release_pending(phone_number_id: str, wa_id: str) -> None:
    """Drop the reservation (the send failed — the human never received the question)."""
    await whatsapp_correlation_store.release_correlation(correlation_key(phone_number_id, wa_id))


async def release_pending_for(phone_number_id: str, wa_id: str, interaction_id: str) -> bool:
    """Drop the pair's reservation ONLY if it is held for ``interaction_id``; True when released.

    A different ask's record, or no record at all, is left untouched and returns False.
    """
    async with whatsapp_redis() as redis:
        return await release_pending_reply_for(
            redis, _pending_key(correlation_key(phone_number_id, wa_id)), interaction_id
        )


async def peek_pending(phone_number_id: str, wa_id: str) -> PendingQuestion | None:
    """Read the FULL pending record WITHOUT claiming it (``GET``, no ``DEL``); ``None`` when there is none.

    The adapter-private decode surface: the shared ladder reads only the port fields
    (via :meth:`WhatsAppCorrelationStore.get_correlation`), but the channel needs the
    rich record — ``options`` to map an interactive tap to its answer, ``schema`` to
    coerce a Flow response and to know the ask is form-shaped, ``question`` +
    ``rejections`` to re-send a fresh Flow on a rejection. Non-destructive, so a
    stale/malformed reply never removes a live ask a concurrent genuine reply could
    still answer.
    """
    return await _read_pending(correlation_key(phone_number_id, wa_id))


async def bump_rejections(phone_number_id: str, wa_id: str, question: PendingQuestion) -> None:
    """Record one more door rejection on the STILL-HELD pending record, preserving its remaining budget as the TTL.

    Called after the shared ladder returned RETRY_KEPT for a form ask and the channel
    re-sent a fresh Flow: the ladder kept the reservation, so this is an in-place
    overwrite (no set-if-absent guard needed — the one-pending reservation means no other
    reservation can take the pair while ours is held). A record past its deadline is left to expire.
    """
    remaining = seconds_until(question.timeout_at)
    if remaining <= 0:
        return
    value = _encode_pending(replace(question, rejections=question.rejections + 1))
    async with whatsapp_redis() as redis:
        await redis.set(_pending_key(correlation_key(phone_number_id, wa_id)), value, ex=remaining)


class WhatsAppCorrelationStore:
    """Satisfy the contract :class:`~tai42_contract.channels.CorrelationStore` over the plugin-owned pending keys.

    Backed by the ``channel:whatsapp:pending:{pnid}:{wa_id}`` keys.
    The shared inbound-answer ladder uses ONLY this port surface (a non-destructive
    ``get`` peek and an idempotent ``release``). The channel keeps its richer decode
    state — ``options``/``schema``/``question``/``rejections`` — in the SAME stored
    record and reads it through the adapter-private :func:`peek_pending`; this port
    projects that record down to the :class:`Correlation` fields the ladder needs
    (``callback_url``, ``interaction_id``, ``ttl_deadline`` and the digression policy
    + per-send ``wording`` it reads at a 400). ``set_correlation`` (used for conformance and by any
    port-only caller) writes a minimal text-ask-shaped record — the rich deliver path uses
    :func:`reserve_pending` instead.
    """

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        """Reserve ``key`` for ``entry`` with a ``ttl_seconds`` expiry unless it is held already.

        True when it was free and is now held, False when a question is already pending for the pair.
        """
        value = _encode_pending(
            PendingQuestion(
                callback_url=entry.callback_url,
                timeout_at=entry.ttl_deadline,
                interaction_id=entry.interaction_id,
                on_mismatch=entry.on_mismatch.value,
                wording=entry.wording.model_dump(mode="json") if entry.wording is not None else None,
            )
        )
        async with whatsapp_redis() as redis:
            return await set_pending_reply(redis, _pending_key(key), value, ttl_seconds=ttl_seconds)

    async def get_correlation(self, key: str) -> Correlation | None:
        """Return the pending record's port fields under ``key``, or ``None`` — a non-destructive peek."""
        record = await _read_pending(key)
        if record is None:
            return None
        return Correlation(
            callback_url=record.callback_url,
            interaction_id=record.interaction_id or "",
            ttl_deadline=record.timeout_at,
            on_mismatch=AnswerMismatchPolicy(record.on_mismatch),
            wording=Wording.model_validate(record.wording) if record.wording is not None else None,
        )

    async def release_correlation(self, key: str) -> None:
        """Drop any reservation under ``key``, idempotently (a no-op when free)."""
        async with whatsapp_redis() as redis:
            await redis.delete(_pending_key(key))


# Module-level singleton: the store is stateless, so one instance serves the deliver
# and inbound paths (the channel hands it to the shared ladder explicitly).
whatsapp_correlation_store = WhatsAppCorrelationStore()


def claim_inbound(claim_key: str) -> AbstractAsyncContextManager[bool]:
    """Claim one inbound message (its ``wamid``, or a notice keyed under it) for the dedupe window.

    Yields True when this delivery holds the claim; the claim is dropped when the body raises
    (:func:`~tai42_kit.conversations.inbound_claim.claim_inbound_delivery`).
    """
    return claim_inbound_delivery(whatsapp_redis, _seen_key(claim_key), ttl_seconds=whatsapp_settings().dedupe_ttl)


async def mark_known_contact(phone_number_id: str, wa_id: str) -> None:
    """Record that this pair sent an inbound message, with a rolling window TTL.

    The TTL is ``CHANNEL_WHATSAPP_TEMPLATE_CONTACT_WINDOW_DAYS`` days and is
    refreshed on every inbound (a rolling "seen within N days"). A window of 0
    disables tracking (allowlist-only template sends) — nothing is written.
    """
    window_days = whatsapp_settings().template_contact_window_days
    if window_days <= 0:
        return
    ttl = window_days * 86_400
    async with whatsapp_redis() as redis:
        await redis.set(_contact_key(phone_number_id, wa_id), "1", ex=ttl)


async def mark_reply_window(phone_number_id: str, wa_id: str, opened_at: datetime) -> None:
    """Advance this pair's reply window to ``opened_at`` + 24 hours, never moving it back.

    ``opened_at`` is the participant message's time; a value later than now is taken as now, so a
    clock ahead of this replica's can never lengthen the window. A message whose window already
    closed writes nothing.
    """
    now = datetime.now(UTC)
    async with whatsapp_redis() as redis:
        await advance_reply_window(
            redis,
            _reply_window_key(phone_number_id, wa_id),
            opened_at=min(opened_at, now),
            window_seconds=_REPLY_WINDOW_SECONDS,
            now=now,
        )


async def reply_window(phone_number_id: str, wa_id: str) -> ReplyWindow:
    """This pair's reply window now: ``open`` until its close time, else ``closed``.

    A stored value that is not an integer raises ``ValueError``.
    """
    async with whatsapp_redis() as redis:
        return await read_reply_window(redis, _reply_window_key(phone_number_id, wa_id), now=datetime.now(UTC))


async def is_known_contact(phone_number_id: str, wa_id: str) -> bool:
    """Whether this pair sent an inbound message within the current window."""
    async with whatsapp_redis() as redis:
        return bool(await redis.exists(_contact_key(phone_number_id, wa_id)))
