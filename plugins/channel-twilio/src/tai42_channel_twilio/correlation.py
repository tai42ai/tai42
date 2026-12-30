"""Pending-question correlation store (plugin-owned Redis) — the ``CorrelationStore`` contract port.

Implements the :class:`~tai42_contract.channels.CorrelationStore` port with the kit's
:class:`~tai42_kit.conversations.pending_reply.RedisCorrelationStore` over the
``channel:twilio:pending:{twilio}:{human}`` keys.

SMS has no threading, so the only correlation key is the number pair
(<Twilio number>, <human number>), collapsed to the opaque ``"{twilio}:{human}"``
string the port never interprets. AT MOST ONE pending question per pair — a set-if-absent
reservation (:func:`reserve_pending`); a second concurrent question is refused with the kit's
``PendingReplyExistsError``. The value is the delivery's
:class:`~tai42_contract.channels.Correlation` (callback_url + interaction_id +
ttl_deadline); the key TTL is the remaining answer budget, so an expired question
cannot capture a later reply.

The shared inbound-answer ladder reads the record with a NON-destructive peek
(``get_correlation``) and drops it only on a terminal outcome (``release_correlation``,
idempotent): a kept (retry-in-place) rejection leaves the record untouched. When the platform
takes a delivered question down, :func:`release_pending_for` drops the pair's record atomically
ONLY while it is still held for that question's interaction id, so a newer ask's hold on the same
pair is never released. Each inbound ``MessageSid`` is claimed before anything is done with it
(:func:`claim_delivery` / :func:`settle_delivery`, the kit's inbound-delivery lease), so a redelivered
or overlapping webhook never re-forwards a peeked-but-not-released reply.

A WhatsApp pair (``whatsapp:``-prefixed numbers) also keeps a REPLY-WINDOW key holding the close
time of WhatsApp's 24-hour customer service window (the latest inbound's receive time + 24 hours,
in epoch milliseconds) that expires at that instant; it is the kit's shared reply-window store,
advanced on every inbound and never moved back. The receive time is the FIRST receipt of the
inbound's ``MessageSid``: a FIRST-RECEIVED key per sid, written set-if-absent and kept for the
window's length, so a webhook retry opens the window from the same instant as the first delivery.
An SMS pair has no window and keeps no key.
"""

from __future__ import annotations

from collections.abc import Awaitable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import Final, cast

from tai42_contract.app import tai42_app
from tai42_contract.channels import Correlation, ReplyWindow
from tai42_contract.interactions.models import AnswerMismatchPolicy, Wording
from tai42_kit.clients.impl.redis import KitAsyncRedis, RedisClient
from tai42_kit.conversations.inbound_claim import (
    DeliveryClaim,
    claim_inbound_delivery,
    settle_inbound_delivery,
)
from tai42_kit.conversations.pending_reply import RedisCorrelationStore
from tai42_kit.conversations.reply_window import advance_reply_window, read_reply_window

from tai42_channel_twilio.settings import twilio_redis_settings, twilio_settings

# WhatsApp's customer service window over Twilio: a free-form message is allowed for 24 hours
# after the participant's latest inbound message. A vendor rule, so not an operator setting.
_REPLY_WINDOW_SECONDS: Final = 86_400

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND: Final = timedelta(milliseconds=1)

# The address prefix Twilio gives a WhatsApp number; an SMS number has none.
WHATSAPP_ADDRESS_PREFIX: Final = "whatsapp:"


def correlation_key(twilio_number: str, human_number: str) -> str:
    """The opaque correlation key for a number pair — the store's ``key``."""
    return f"{twilio_number}:{human_number}"


def _seen_key(message_sid: str) -> str:
    return f"channel:twilio:seen:{message_sid}"


def _reply_window_key(twilio_number: str, human_number: str) -> str:
    return f"channel:twilio:reply-window:{twilio_number}:{human_number}"


def _first_received_key(message_sid: str) -> str:
    return f"channel:twilio:first-received:{message_sid}"


def open_redis() -> AbstractAsyncContextManager[KitAsyncRedis]:
    """The plugin's pooled Redis connection for one step."""
    return tai42_app.clients.client_ctx(RedisClient, twilio_redis_settings())


# The store is stateless, so one instance serves the deliver and inbound paths (the channel hands
# it to the shared ladder explicitly).
twilio_correlation_store = RedisCorrelationStore("channel:twilio:pending:", open_redis)


async def reserve_pending(
    twilio_number: str,
    human_number: str,
    callback_url: str,
    interaction_id: str,
    timeout_at: datetime,
    *,
    on_mismatch: AnswerMismatchPolicy,
    wording: Wording | None,
) -> None:
    """Reserve the pair for one question until ``timeout_at``.

    A spent deadline raises ``ChannelDeliveryError``; a pair that already holds a question raises
    the kit's ``PendingReplyExistsError``. The ask's ``on_mismatch`` digression policy and its
    per-send ``wording`` catalogue are carried from the delivery onto the record, so the shared
    answer ladder reads the caller's refusal sentence and policy when a typed reply is rejected.
    """
    entry = Correlation(
        callback_url=callback_url,
        interaction_id=interaction_id,
        ttl_deadline=timeout_at,
        on_mismatch=on_mismatch,
        wording=wording,
    )
    await twilio_correlation_store.reserve(correlation_key(twilio_number, human_number), entry)


async def release_pending(twilio_number: str, human_number: str) -> None:
    """Drop the reservation (the send failed — the human never received the question)."""
    await twilio_correlation_store.release_correlation(correlation_key(twilio_number, human_number))


async def release_pending_for(twilio_number: str, human_number: str, interaction_id: str) -> bool:
    """Drop the pair's reservation ONLY if it is held for ``interaction_id``; True when released."""
    return await twilio_correlation_store.release_for(correlation_key(twilio_number, human_number), interaction_id)


# Set-if-absent and read back in one atomic step: KEYS[1] = the sid's first-received key, ARGV[1] =
# this receipt's time in epoch milliseconds, ARGV[2] = the key's lifetime in seconds. Returns the
# stored first-receipt time, which is ARGV[1] on the sid's first receipt.
_FIRST_RECEIVED_LUA: Final[str] = (
    "redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) return redis.call('GET', KEYS[1])"
)


async def claim_delivery(delivery_id: str) -> DeliveryClaim | None:
    """Lease ``delivery_id`` (a ``MessageSid``, or a sid's per-item notice key) before handling it.

    ``None`` = already handled; ``DeliveryInFlightError`` = another delivery is handling it now.
    """
    async with open_redis() as redis:
        return await claim_inbound_delivery(redis, _seen_key(delivery_id))


def settle_delivery(claim: DeliveryClaim) -> AbstractAsyncContextManager[None]:
    """Mark ``claim`` handled for ``dedupe_ttl`` when the block returns; release it when the block raises."""
    return settle_inbound_delivery(open_redis, claim, window_seconds=twilio_settings().dedupe_ttl)


async def mark_reply_window(twilio_number: str, human_number: str, message_sid: str) -> None:
    """Advance this WhatsApp pair's reply window to the sid's first receipt + 24 hours, never moving it back.

    Twilio's inbound webhook carries no message time, so the receive time opens the window: the
    time ``message_sid`` was FIRST received, recorded set-if-absent for the window's length, so a
    retry of the same sid never moves the window. A stored first-receipt time that is not an
    integer raises ``ValueError`` and advances nothing.
    """
    now = datetime.now(UTC)
    now_ms = (now - _EPOCH) // _MILLISECOND
    async with open_redis() as redis:
        stored = await cast(
            "Awaitable[str | bytes]",
            redis.eval(
                _FIRST_RECEIVED_LUA, 1, _first_received_key(message_sid), str(now_ms), str(_REPLY_WINDOW_SECONDS)
            ),
        )
        try:
            first_received_ms = int(stored)
        except ValueError:
            raise ValueError(f"the stored first-receipt time of MessageSid {message_sid!r} is not an integer") from None
        await advance_reply_window(
            redis,
            _reply_window_key(twilio_number, human_number),
            opened_at=_EPOCH + timedelta(milliseconds=first_received_ms),
            window_seconds=_REPLY_WINDOW_SECONDS,
            now=now,
        )


async def reply_window(twilio_number: str, human_number: str) -> ReplyWindow:
    """This pair's reply window now: ``open`` until its close time, else ``closed``.

    A stored value that is not an integer raises ``ValueError``.
    """
    async with open_redis() as redis:
        return await read_reply_window(redis, _reply_window_key(twilio_number, human_number), now=datetime.now(UTC))
