"""A Twilio number's connection: the account a send goes out from and a request came in to."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelAddressError
from tai42_contract.connectors import ConnectionRefusal, ResolvedConnection
from tai42_kit.interactions import MediaIngestOwn

from tai42_channel_twilio.channel_door import CONNECTOR_ID
from tai42_channel_twilio.settings import require_delivery_setting, twilio_settings

logger = logging.getLogger(__name__)

_DEFAULT_CONNECTION_ENV = "CHANNEL_TWILIO_DEFAULT_CONNECTION"


class TwilioConnectionOwn(BaseModel):
    """What a number's connection sets for itself; what it leaves unset is the installation's."""

    model_config = ConfigDict(extra="forbid")

    media: MediaIngestOwn = Field(
        default_factory=MediaIngestOwn, description="The largest files, and the file types, it receives."
    )


@dataclass(frozen=True, slots=True)
class TwilioAccount:
    """One connected number, the credential of the Twilio account it belongs to, and the connection's own settings."""

    connection_id: str
    number: str
    account_sid: str
    auth_token: SecretStr
    settings: TwilioConnectionOwn = field(default_factory=TwilioConnectionOwn)

    @property
    def basic_auth(self) -> tuple[str, str]:
        """The HTTP Basic pair every request to Twilio carries, the token revealed."""
        return self.account_sid, self.auth_token.get_secret_value()


def account_of(connection: ResolvedConnection) -> TwilioAccount:
    """The account ``connection`` holds, with its own settings; ``ChannelAddressError`` where it names no number."""
    if connection.account_identity is None:
        raise ChannelAddressError(f"Connection {connection.id} names no Twilio number.")
    return TwilioAccount(
        connection_id=connection.id,
        number=connection.account_identity,
        account_sid=connection.details["account_sid"],
        auth_token=connection.credential.fields["auth_token"],
        settings=TwilioConnectionOwn.model_validate(connection.settings),
    )


async def sending_account(sender_identity: str | None) -> TwilioAccount:
    """The account a send goes out from: ``sender_identity``'s, else the default connection's.

    Raises ``ChannelAddressError`` where no connection stands or the resolver refuses it, and
    ``ChannelDeliveryError`` where no sender is given and no default connection is set.
    """
    if sender_identity is not None:
        connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, sender_identity)
        absent = f"No Twilio connection stands for {sender_identity}."
    else:
        connection_id = _default_connection_id()
        connection = await tai42_app.connectors.resolve_by_id(connection_id)
        absent = _no_default_connection(connection_id)
    if connection is None:
        raise ChannelAddressError(absent)
    if isinstance(connection, ConnectionRefusal):
        raise ChannelAddressError(connection.text)
    return account_of(connection)


async def receiving_account(number: str) -> TwilioAccount | None:
    """The account a request to ``number`` came in to, or ``None`` (logged) where no connection is served."""
    connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, number)
    if connection is None:
        logger.warning("twilio: no connection stands for %s", number)
        return None
    if isinstance(connection, ConnectionRefusal):
        logger.warning("twilio: the connection of %s is not served: %s", number, connection.text)
        return None
    return account_of(connection)


async def default_number() -> str:
    """The default connection's number, whether or not the connection is served now."""
    connection_id = _default_connection_id()
    for facts in await tai42_app.connectors.list_connections(CONNECTOR_ID):
        if facts.connection_id == connection_id and facts.account_identity is not None:
            return facts.account_identity
    raise ChannelAddressError(_no_default_connection(connection_id))


def _default_connection_id() -> str:
    return require_delivery_setting(twilio_settings().default_connection, _DEFAULT_CONNECTION_ENV)


def _no_default_connection(connection_id: str) -> str:
    return f"{_DEFAULT_CONNECTION_ENV} names connection {connection_id}, and no Twilio connection stands under it."
