"""The Telegram correlation store — the contract :class:`CorrelationStore` port.

One Redis string key per delivered question::

    channel:telegram:corr:{chat_id}:{message_id} -> a JSON :class:`Correlation` record

The correlation key is the ForceReply anchor scoped by its chat:
``{chat_id}:{message_id}`` (see :func:`scoped_correlation_key`). A Telegram
``message_id`` is minted by ``sendMessage`` and is unique only PER CHAT — the SAME
integer is reused across different chats — so on a multi-recipient bot a reply
carrying ``message_id=N`` in chat B would collide with a pending ask anchored on
``message_id=N`` in chat A if the key were the bare id. Scoping by the chat id the
message belongs to keeps each chat's anchors in their own namespace: the writer
passes the chat it delivered to, the reader derives it from the incoming update's
chat, so a cross-chat answer can never resolve another chat's ask. The value is the
delivery's :class:`~tai42_contract.channels.Correlation` (callback_url +
interaction_id + ttl_deadline). Written by ``TelegramChannel.deliver`` after
``sendMessage`` returns, read by the shared inbound-answer ladder to route the
ForceReply answer, expired by Redis at the question's deadline (TTL = remaining
budget). Connection from :class:`TelegramCorrelationSettings`
(``CHANNEL_TELEGRAM_REDIS_URL``).

The reservation is ``SET NX``: one pending ask per ``{chat_id}:{message_id}`` anchor,
so a delivery never silently overwrites a live reservation on the same anchor. The NX
makes the one-pending guarantee explicit at the port.

Each update (``channel:telegram:seen:{update_id}``), and each refused media's notice, is
claimed through the kit's inbound-delivery guard (:func:`claim_delivery` /
:func:`settle_delivery`), so a redelivered update is handled once.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager
from typing import cast

from pydantic import BaseModel, ConfigDict
from tai42_contract.app import tai42_app
from tai42_contract.channels import Correlation
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.conversations.correlation_record import read_correlation_record, reserve_correlation_record
from tai42_kit.conversations.inbound_delivery import (
    DeliveryClaim,
    claim_inbound_delivery,
    settle_inbound_delivery,
)

from tai42_channel_telegram.settings import (
    TelegramCorrelationSettings,
    telegram_correlation_settings,
    telegram_settings,
)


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


_KEY_PREFIX = "channel:telegram:corr:"
# A parallel per-anchor record holding the tappable option list for a message that
# carries an inline keyboard (a select / suggested-reply ask, or a notify with typed
# options / sections). The contract :class:`Correlation` has no options field, so the
# ``callback_data`` a button tap reports is mapped back to the exact :class:`StoredOption`
# (its text, and any author-set id / description) through this side record — keyed by the
# SAME chat-scoped anchor the callback query reports (a Telegram ``message_id`` is unique
# only per chat, so the chat id scopes it exactly as the correlation key). It is
# independent of the correlation record (a notify carries options but no correlation), so
# it is set and read on its own key.
_OPTIONS_KEY_PREFIX = "channel:telegram:opts:"
# A marker per handled item (a refused media's notice), so a redelivered update repeats no
# notice; it expires after the configured dedupe window.
_SEEN_KEY_PREFIX = "channel:telegram:seen:"


def scoped_correlation_key(chat_id: str, message_id: str) -> str:
    """The chat-scoped correlation key for a message: ``{chat_id}:{message_id}``.

    A Telegram ``message_id`` is unique only PER CHAT, so the chat the message belongs
    to must scope it — otherwise a reply/tap carrying ``message_id=N`` in one chat could
    resolve a pending ask anchored on ``message_id=N`` in another. The writer passes the
    chat it delivered to; the reader passes the incoming update's chat.
    """
    return f"{chat_id}:{message_id}"


def _key(correlation_key: str) -> str:
    return f"{_KEY_PREFIX}{correlation_key}"


def _options_key(chat_id: str, message_id: str) -> str:
    return f"{_OPTIONS_KEY_PREFIX}{scoped_correlation_key(chat_id, message_id)}"


async def set_options(chat_id: str, message_id: str, options: list[StoredOption], *, ttl_seconds: int) -> None:
    """Store the tappable ``options`` for an inline-keyboard anchor with a ``ttl_seconds`` expiry.

    Keyed under its chat-scoped ``{chat_id}:{message_id}``.
    A button tap reports only its ``callback_data`` (the wire token) and the anchor
    ``message_id`` within its chat; this record resolves that token back to the exact
    :class:`StoredOption` — its text (submitted as the turn) and its author-set id /
    description (surfaced as ``params.reply_id`` / ``params.reply_description`` on a bridged
    tap). Scoping by ``chat_id`` matches the correlation key: a Telegram ``message_id`` is
    unique only per chat. ``ttl_seconds`` is the ask's remaining budget (a
    select/suggested-reply ask) or the operator-set notify tap window, and must be positive
    so the record always carries an expiry.
    """
    if ttl_seconds <= 0:
        raise ValueError(f"options record TTL must be positive, got {ttl_seconds}")
    payload = json.dumps([option.model_dump() for option in options])
    async with _redis_ctx() as r:
        await r.set(_options_key(chat_id, message_id), payload, ex=ttl_seconds)


async def get_options(chat_id: str, message_id: str) -> list[StoredOption] | None:
    """The tappable option records stored for ``{chat_id}:{message_id}``, or ``None``.

    No record — unknown, expired, or a message that carried no callback options.
    A non-destructive peek: a resolved tap leaves the record to expire (its anchor is
    single-use and the correlation record is the source of truth the ladder releases),
    so a redelivered callback still resolves the same option rather than erroring.
    """
    async with _redis_ctx() as r:
        # decode_responses=True on this connection, so a hit is always ``str``.
        raw = cast("str | None", await r.get(_options_key(chat_id, message_id)))
    if raw is None:
        return None
    return [StoredOption.model_validate(item) for item in json.loads(raw)]


async def claim_delivery(delivery_id: str) -> DeliveryClaim | None:
    """Lease ``delivery_id`` (an ``update_id``, or an update's notice key) before handling it.

    ``None`` = already handled; ``DeliveryInFlightError`` = another delivery is handling it now.
    """
    async with _redis_ctx() as r:
        return await claim_inbound_delivery(r, f"{_SEEN_KEY_PREFIX}{delivery_id}")


def settle_delivery(claim: DeliveryClaim) -> AbstractAsyncContextManager[None]:
    """Mark ``claim`` handled for ``dedupe_ttl`` when the block returns; release it when the block raises."""
    return settle_inbound_delivery(_redis_ctx, claim, window_seconds=telegram_settings().dedupe_ttl)


def _redis_settings() -> TelegramCorrelationSettings:
    """The correlation-store connection, raising a clear config error when unset."""
    settings = telegram_correlation_settings()
    if not settings.redis_url:
        raise ValueError("Telegram channel correlation store is not configured: set CHANNEL_TELEGRAM_REDIS_URL.")
    return settings


def _redis_ctx():
    return tai42_app.clients.client_ctx(RedisClient, _redis_settings())


class TelegramCorrelationStore:
    """Satisfies :class:`~tai42_contract.channels.CorrelationStore` over plugin-owned Redis string keys.

    The keys are ``channel:telegram:corr:{chat_id}:{message_id}`` (the ``key`` argument is the
    chat-scoped :func:`scoped_correlation_key`).

    Stateless — the Redis connection is read at each call so a live-reload picks up a
    rotated URL with no stale per-instance snapshot.
    """

    async def set_correlation(self, key: str, entry: Correlation, *, ttl_seconds: int) -> bool:
        """Reserve ``key`` for ``entry`` NX with a ``ttl_seconds`` expiry.

        ``key`` is the chat-scoped ``{chat_id}:{message_id}`` anchor. Returns True when
        the anchor was free and is now held; False when it is already held.
        """
        async with _redis_ctx() as r:
            return await reserve_correlation_record(r, _key(key), entry, ttl_seconds=ttl_seconds)

    async def get_correlation(self, key: str) -> Correlation | None:
        """The pending question's record under ``key``, or ``None`` (unknown/expired).

        A non-destructive peek — it neither drops nor refreshes the reservation.
        """
        async with _redis_ctx() as r:
            return await read_correlation_record(r, _key(key))

    async def release_correlation(self, key: str) -> None:
        """Drop any reservation under ``key``, idempotently (a no-op when free)."""
        async with _redis_ctx() as r:
            await r.delete(_key(key))


# Module-level singleton: the store is stateless, so one instance serves the deliver
# and inbound paths (the channel hands it to the shared ladder explicitly).
telegram_correlation_store = TelegramCorrelationStore()
