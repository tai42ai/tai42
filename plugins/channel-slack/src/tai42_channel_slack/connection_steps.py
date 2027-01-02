"""What the plugin does as a workspace's connection is made and let go of."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import SecretStr
from tai42_contract.connectors.models import ConnectionRecord
from tai42_contract.connectors.steps import Account, ConnectionSteps, StepRefusal
from tai42_kit.interactions import media_ingest_own_checked

from tai42_channel_slack.client import SlackCallError, auth_revoke, auth_test
from tai42_channel_slack.connection import BOT_TOKEN_FIELD, BOT_USER_ID_DETAIL, SlackConnectionOwn


async def _verify(_way: str, fields: Mapping[str, SecretStr]) -> Account:
    """The workspace the pasted token is installed in, and its bot; a token Slack refuses is refused in its word."""
    answer = await auth_test(fields[BOT_TOKEN_FIELD])
    if answer.get("ok") is not True:
        raise StepRefusal(str(answer.get("error")))
    return Account(
        identity=answer["team_id"], details={BOT_USER_ID_DETAIL: answer["user_id"], "team_name": answer["team"]}
    )


async def _revoke(connection: ConnectionRecord) -> None:
    """Revoke the bot's token at Slack; a refusal is a revocation that failed."""
    answer = await auth_revoke(connection.config_values[BOT_TOKEN_FIELD])
    if answer.get("ok") is not True:
        error = str(answer.get("error"))
        raise SlackCallError(f"auth.revoke failed: {error}", error=error)


def _check_settings(settings: SlackConnectionOwn) -> None:
    """Refuse media values that, over the installation's, break a rule of the media settings."""
    media_ingest_own_checked(settings.media)


CONNECTION_STEPS = ConnectionSteps(
    verify=_verify,
    revoke=_revoke,
    connection_settings=SlackConnectionOwn,
    check_connection_settings=_check_settings,
)
