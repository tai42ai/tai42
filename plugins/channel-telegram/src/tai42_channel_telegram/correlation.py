"""What the channel keeps in its Redis (``CHANNEL_TELEGRAM_REDIS_URL``), every key naming the bot it belongs to.

- ``corr:<anchor>`` — the pending question's :class:`~tai42_contract.channels.Correlation`, one per
  anchor, held until the question's deadline: a second reservation of a held anchor is refused with
  the kit's ``PendingReplyExistsError``.
- ``opts:<anchor>`` — the options of the message's inline keyboard.
- ``ask:<interaction id>`` — the anchor a question's two records stand under, so a question that ends
  at another door releases them (:func:`release_ask`).
- ``<bot id>:seen:<delivery id>`` — the lease of one inbound delivery, so a repeated one is handled once.

The anchor is ``<bot id>:<chat id>:<message id>`` (:func:`scoped_correlation_key`): Telegram numbers
messages per chat, and one person's chats with two bots share the chat id.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from typing import cast

from pydantic import BaseModel, ConfigDict
from redis.exceptions import RedisError
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients.impl.redis import KitAsyncRedis, RedisClient
from tai42_kit.conversations.inbound_claim import (
    DeliveryClaim,
    claim_inbound_delivery,
    settle_inbound_delivery,
)
from tai42_kit.conversations.pending_reply import RedisCorrelationStore

from tai42_channel_telegram.settings import telegram_correlation_settings, telegram_settings


class StoredOption(BaseModel):
    """One tappable option kept in a message's side record.

    So an inbound ``callback_query`` maps its ``callback_data`` back to the option it stands for.
    ``callback_data`` is the token that rides the wire on the button — an author-set id
    echoed verbatim when it fits Telegram's 64-byte cap, else a channel-minted token — and
    is what the inbound tap reports; the reader matches it against this field. ``text`` is
    the option label, submitted verbatim as the participant's turn (an answer, or a bridged
    message). ``id`` is the author-set stable :class:`~tai42_contract.channels.ReplyOption`
    id — kept independently of ``callback_data`` (the wire token may be minted even when an
    id was set) and surfaced as ``params.reply_id`` on a bridged tap; ``None`` when the
    author set none. ``description`` is a sectioned-row's optional secondary line, surfaced
    as ``params.reply_description`` on a bridged tap. Frozen.
    """

    model_config = ConfigDict(frozen=True)

    callback_data: str
    text: str
    id: str | None = None
    description: str | None = None


_CORRELATION_PREFIX = "channel:telegram:corr:"
_OPTIONS_PREFIX = "channel:telegram:opts:"
_ASK_PREFIX = "channel:telegram:ask:"


def scoped_correlation_key(bot_id: str, chat_id: str, message_id: str) -> str:
    """The anchor of a message a bot sent: ``<bot id>:<chat id>:<message id>``.

    The writer passes the numeric chat Telegram delivered to, the reader the incoming update's chat.
    """
    return f"{bot_id}:{chat_id}:{message_id}"


async def set_options(anchor: str, options: list[StoredOption], *, ttl_seconds: int) -> None:
    """Store the tappable ``options`` of the message at ``anchor`` for ``ttl_seconds``.

    A tap reports only its ``callback_data`` and the message; this record gives back the exact
    :class:`StoredOption`. ``ttl_seconds`` must be positive, so the record always expires.
    """
    if ttl_seconds <= 0:
        raise ValueError(f"options record TTL must be positive, got {ttl_seconds}")
    payload = json.dumps([option.model_dump() for option in options])
    async with redis_ctx() as r:
        await r.set(f"{_OPTIONS_PREFIX}{anchor}", payload, ex=ttl_seconds)


async def get_options(anchor: str) -> list[StoredOption] | None:
    """The options stored for the message at ``anchor``, or ``None`` where none stand.

    The read leaves the record, so a redelivered tap still resolves the same option.
    """
    async with redis_ctx() as r:
        # decode_responses=True on this connection, so a hit is always ``str``.
        raw = cast("str | None", await r.get(f"{_OPTIONS_PREFIX}{anchor}"))
    if raw is None:
        return None
    return [StoredOption.model_validate(item) for item in json.loads(raw)]


async def keep_ask_anchor(interaction_id: str, anchor: str, *, ttl_seconds: int) -> None:
    """Keep the ``anchor`` the question ``interaction_id`` was sent under, for the question's lifetime."""
    async with redis_ctx() as r:
        await r.set(f"{_ASK_PREFIX}{interaction_id}", anchor, ex=ttl_seconds)


async def release_ask(interaction_id: str) -> None:
    """Drop what was kept for the question ``interaction_id``: its correlation, its options and its anchor.

    The correlation goes only while it still names the question. Nothing kept is nothing done. The
    anchor goes last, so a release cut short is finished by the next one; a store fault raises a
    retryable :class:`~tai42_contract.channels.ChannelDeliveryError`.
    """
    ask_key = f"{_ASK_PREFIX}{interaction_id}"
    try:
        async with redis_ctx() as r:
            anchor = cast("str | None", await r.get(ask_key))
            if anchor is None:
                return
            await telegram_correlation_store.release_for(anchor, interaction_id)
            await r.delete(f"{_OPTIONS_PREFIX}{anchor}")
            await r.delete(ask_key)
    except RedisError as exc:
        raise ChannelDeliveryError(
            f"could not release the settled question {interaction_id}: {exc}", retryable=True
        ) from exc


async def claim_delivery(bot_id: str, delivery_id: str) -> DeliveryClaim | None:
    """Lease ``delivery_id`` (an ``update_id``, or an update's notice key) of the bot ``bot_id`` before handling it.

    ``None`` = already handled; ``DeliveryInFlightError`` = another delivery is handling it now.
    """
    async with redis_ctx() as r:
        return await claim_inbound_delivery(r, f"channel:telegram:{bot_id}:seen:{delivery_id}")


def settle_delivery(claim: DeliveryClaim) -> AbstractAsyncContextManager[None]:
    """Mark ``claim`` handled for ``dedupe_ttl`` when the block returns; release it when the block raises."""
    return settle_inbound_delivery(redis_ctx, claim, window_seconds=telegram_settings().dedupe_ttl)


def redis_ctx() -> AbstractAsyncContextManager[KitAsyncRedis]:
    """The plugin's pooled Redis connection for one step (``CHANNEL_TELEGRAM_REDIS_URL``)."""
    return tai42_app.clients.client_ctx(RedisClient, telegram_correlation_settings())


# The store is stateless — the Redis connection is read at each call, so a live-reload picks up a
# rotated URL — and one instance serves the deliver and inbound paths (the channel hands it to the
# shared ladder explicitly). The ``key`` argument is the anchor (:func:`scoped_correlation_key`).
telegram_correlation_store = RedisCorrelationStore(_CORRELATION_PREFIX, redis_ctx)
