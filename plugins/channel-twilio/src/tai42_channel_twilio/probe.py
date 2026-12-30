"""The probe's one read of Twilio: does a connected number's credential still stand?"""

from __future__ import annotations

from tai42_contract.connectors.models import ResolvedConnection
from tai42_kit.conversations.connection_probe import start_connection_probe

from tai42_channel_twilio.channel_door import CONNECTOR_ID
from tai42_channel_twilio.client import read_account
from tai42_channel_twilio.connection import account_of
from tai42_channel_twilio.correlation import open_redis


async def _read_credential(connection: ResolvedConnection) -> str | None:
    return await read_account(account_of(connection))


async def start_probe() -> None:
    """Start the probe of the numbers' connections for the generation that serves now."""
    start_connection_probe(CONNECTOR_ID, open_redis, _read_credential)
