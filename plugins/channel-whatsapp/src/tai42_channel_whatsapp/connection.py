"""The number a WhatsApp call goes out from, read from its connection at the moment of use.

A connection of the ``whatsapp`` connector is one business phone number: its account identity is the
number's ``phone_number_id``, its details name the messaging account that owns it, its settings are the
number's own, and its credential carries the access token. Each read asks the platform once and keeps nothing.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import httpx
from pydantic import Field, SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelAddressError
from tai42_contract.connectors.models import ConnectionRefusal, ResolvedConnection
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import own_model_of, own_over

from tai42_channel_whatsapp.graph import GraphRefusedError, send_request
from tai42_channel_whatsapp.settings import WhatsAppSettings, require_delivery_setting, whatsapp_settings

logger = logging.getLogger(__name__)

#: The connector whose connections are WhatsApp numbers.
CONNECTOR_ID = "whatsapp"

_DEFAULT_CONNECTION_ENV = "CHANNEL_WHATSAPP_DEFAULT_CONNECTION"


class WhatsAppSettingsOwn(own_model_of(WhatsAppSettings, fields=["template_contact_window_days"])):
    """The channel's settings a number sets for itself; one left unset is the installation's."""


class WhatsAppConnectionOwn(WhatsAppSettingsOwn):
    """What a number's connection sets for itself: settings of the channel, and the media it receives."""

    media: MediaIngestOwn = Field(
        default_factory=MediaIngestOwn, description="The largest files, and the file types, it receives."
    )


@dataclass(frozen=True)
class SendingNumber:
    """One number: its messaging account ``waba_id``, the access token a call from it carries, its own settings."""

    connection_id: str
    phone_number_id: str
    waba_id: str
    access_token: SecretStr
    settings: WhatsAppConnectionOwn = field(default_factory=WhatsAppConnectionOwn)


def connection_settings(number: SendingNumber) -> WhatsAppSettings:
    """The channel's settings for ``number``: the installation's, with the number's own laid over them."""
    own = WhatsAppSettingsOwn.model_validate(number.settings.model_dump(exclude={"media"}))
    return own_over(whatsapp_settings(), own)


def _sending_number(connection: ResolvedConnection, phone_number_id: str) -> SendingNumber:
    return SendingNumber(
        connection_id=connection.id,
        phone_number_id=phone_number_id,
        waba_id=connection.details["waba_id"],
        access_token=connection.credential.fields["access_token"],
        settings=WhatsAppConnectionOwn.model_validate(connection.settings),
    )


async def number_by_account(phone_number_id: str) -> SendingNumber | ConnectionRefusal | None:
    """The number ``phone_number_id``: the resolver's refusal where its connection is not served, ``None`` for none."""
    connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, phone_number_id)
    if connection is None or isinstance(connection, ConnectionRefusal):
        return connection
    return _sending_number(connection, phone_number_id)


def _default_connection_id() -> str:
    return require_delivery_setting(whatsapp_settings().default_connection, _DEFAULT_CONNECTION_ENV)


def _no_default_number(connection_id: str) -> ChannelAddressError:
    return ChannelAddressError(f"{_DEFAULT_CONNECTION_ENV} names {connection_id}, which is no WhatsApp connection.")


async def _default_number() -> SendingNumber | ConnectionRefusal:
    connection_id = _default_connection_id()
    connection = await tai42_app.connectors.resolve_by_id(connection_id)
    if isinstance(connection, ConnectionRefusal):
        return connection
    if connection is None or connection.account_identity is None:
        raise _no_default_number(connection_id)
    return _sending_number(connection, connection.account_identity)


async def sending_number(sender_identity: str | None) -> SendingNumber:
    """The number a send goes out from: ``sender_identity``'s, else the default connection's.

    Raises ``ChannelAddressError`` where the connection is refused, with the resolver's text, or where
    none stands, and ``ChannelDeliveryError`` where no sender is given and no default is set.
    """
    if sender_identity is None:
        number = await _default_number()
    else:
        number = await number_by_account(sender_identity)
    if number is None:
        raise ChannelAddressError(f"The WhatsApp number {sender_identity} has no connection.")
    if isinstance(number, ConnectionRefusal):
        raise ChannelAddressError(number.text)
    return number


async def sending_identity(sender_identity: str | None) -> str:
    """The ``phone_number_id`` a send went out from: ``sender_identity``, else the default connection's.

    The default connection's is read whether or not the connection is served, and no credential is read.
    """
    if sender_identity is not None:
        return sender_identity
    connection_id = _default_connection_id()
    for facts in await tai42_app.connectors.list_connections(CONNECTOR_ID):
        if facts.connection_id == connection_id and facts.account_identity is not None:
            return facts.account_identity
    raise _no_default_number(connection_id)


async def graph_call(
    number: SendingNumber,
    url: str,
    payload: dict[str, object] | None = None,
    *,
    asked: str,
    method: str = "post",
    params: dict[str, str] | None = None,
) -> httpx.Response:
    """:func:`~tai42_channel_whatsapp.graph.send_request` with ``number``'s token.

    Meta's refusal of the token itself is written on the number's connection. The call's answer is the
    refusal whether or not that write lands.
    """
    try:
        return await send_request(
            url, payload, asked=asked, access_token=number.access_token, method=method, params=params
        )
    except GraphRefusedError as refusal:
        if refusal.refuses_credential:
            await _write_refusal(number.connection_id, refusal)
        raise


async def _write_refusal(connection_id: str, refusal: GraphRefusedError) -> None:
    try:
        await tai42_app.connectors.write_error(connection_id, refusal.vendor_text)
    except Exception:
        # The connection may have been revoked or removed since it was read; the caller raises the refusal.
        logger.warning("the refused credential of connection %s could not be written", connection_id, exc_info=True)
