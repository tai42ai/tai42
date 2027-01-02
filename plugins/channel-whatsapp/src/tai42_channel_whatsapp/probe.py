"""The probe's one read of Meta: does a number's access token still stand?"""

from __future__ import annotations

from tai42_contract.connectors.models import ResolvedConnection
from tai42_kit.conversations.connection_probe import start_connection_probe

from tai42_channel_whatsapp.connection import CONNECTOR_ID
from tai42_channel_whatsapp.graph import GraphRefusedError, send_request
from tai42_channel_whatsapp.redis_connection import whatsapp_redis
from tai42_channel_whatsapp.settings import whatsapp_settings


async def read_credential(connection: ResolvedConnection) -> str | None:
    """``None`` where the token stands, Meta's text where Meta refuses the token; any other failure raises."""
    try:
        await send_request(
            f"{whatsapp_settings().api_base_url}/{connection.account_identity}",
            asked="the token's check",
            access_token=connection.credential.fields["access_token"],
            method="get",
            params={"fields": "id"},
        )
    except GraphRefusedError as refusal:
        if refusal.refuses_credential:
            return refusal.vendor_text
        raise
    return None


def start_probe() -> None:
    """Start the probe of the numbers' connections for the generation that serves now."""
    start_connection_probe(CONNECTOR_ID, whatsapp_redis, read_credential)
