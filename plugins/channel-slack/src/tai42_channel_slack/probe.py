"""The probe's one read of Slack: does a workspace's bot token still stand?"""

from __future__ import annotations

from tai42_contract.connectors.models import ResolvedConnection
from tai42_kit.conversations.connection_probe import start_connection_probe

from tai42_channel_slack.client import SlackCallError, auth_test
from tai42_channel_slack.connection import BOT_TOKEN_FIELD, CONNECTOR_ID, CREDENTIAL_REFUSALS
from tai42_channel_slack.correlation import open_redis


async def read_credential(connection: ResolvedConnection) -> str | None:
    """``None`` where the token stands, Slack's error word where it refuses the token; any other answer raises."""
    answer = await auth_test(connection.credential.fields[BOT_TOKEN_FIELD])
    if answer.get("ok") is True:
        return None
    error = str(answer.get("error"))
    if error in CREDENTIAL_REFUSALS:
        return error
    raise SlackCallError(f"auth.test failed: {error}", error=error)


async def start_probe() -> None:
    """Start the probe of the workspaces' connections for the generation that serves now."""
    start_connection_probe(CONNECTOR_ID, open_redis, read_credential)
