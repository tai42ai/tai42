"""The bot a call is made as, and the settings it sets for itself, read from its connection at every use."""

from __future__ import annotations

import logging
from typing import NamedTuple

from pydantic import Field
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelAddressError
from tai42_contract.connectors.models import ConnectionRefusal, ResolvedConnection
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import own_model_of, own_over

from tai42_channel_telegram.settings import TelegramSettings, require_address_setting, telegram_settings

logger = logging.getLogger(__name__)

#: The connector whose connections are this channel's bots.
CONNECTOR_ID = "telegram"

#: The credential field holding a bot's token, on either way of connecting.
BOT_TOKEN_FIELD = "bot_token"  # noqa: S105 - the key a connection keeps its bot's token under


class _TelegramOwn(own_model_of(TelegramSettings, fields=("option_tap_ttl_seconds",))):
    """The channel's settings a bot may set for itself."""


class TelegramConnectionOwn(_TelegramOwn):
    """What a bot's connection sets for itself; one left unset is the installation's."""

    media: MediaIngestOwn = Field(
        default_factory=MediaIngestOwn,
        description="Which files people send to the bot are accepted, and how large.",
    )


class Bot(NamedTuple):
    """One connected bot: its numeric id, the connection's account identity, its token, and its own settings."""

    id: str
    token: str
    settings: TelegramConnectionOwn = TelegramConnectionOwn()


def connection_settings(bot: Bot) -> TelegramSettings:
    """The channel's settings as they stand for ``bot``: its own values over the installation's."""
    return own_over(telegram_settings(), _TelegramOwn.model_validate(bot.settings.model_dump(exclude={"media"})))


async def sending_bot(sender_identity: str | None) -> Bot:
    """The bot a send goes out as: the one ``sender_identity`` names, else the default connection's.

    :class:`~tai42_contract.channels.ChannelAddressError` where no connection serves it, with the
    resolver's text where the resolver refused one.
    """
    if sender_identity is not None:
        connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, sender_identity)
        missing = f"no connected Telegram bot has the id {sender_identity}"
    else:
        connection_id = require_address_setting(
            telegram_settings().default_connection, "CHANNEL_TELEGRAM_DEFAULT_CONNECTION"
        )
        connection = await tai42_app.connectors.resolve_by_id(connection_id)
        missing = f"CHANNEL_TELEGRAM_DEFAULT_CONNECTION names no connection: {connection_id}"
    if connection is None:
        raise ChannelAddressError(missing)
    if isinstance(connection, ConnectionRefusal):
        raise ChannelAddressError(connection.text)
    return _bot(connection)


async def served_bot(bot_id: str) -> Bot | None:
    """The bot whose door ``bot_id`` names, or ``None`` where no connection serves it."""
    connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, bot_id)
    if isinstance(connection, ConnectionRefusal):
        logger.warning("telegram bot %s is not served: %s", bot_id, connection.text)
        return None
    return None if connection is None else _bot(connection)


def _bot(connection: ResolvedConnection) -> Bot:
    if connection.account_identity is None:
        raise ChannelAddressError(f"connection {connection.id} names no Telegram bot")
    return Bot(
        connection.account_identity,
        connection.credential.fields[BOT_TOKEN_FIELD].get_secret_value(),
        TelegramConnectionOwn.model_validate(connection.settings),
    )
