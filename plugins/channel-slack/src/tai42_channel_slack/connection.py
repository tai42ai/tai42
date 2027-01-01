"""The workspace connections every Slack call is made with: which one serves an act, and a refused credential's write.

A connection belongs to one workspace, its account identity the workspace id; it holds the bot's token and,
in its details, the bot's user id.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.channels import ChannelAddressError
from tai42_contract.connectors.models import ConnectionRefusal, ResolvedConnection
from tai42_contract.connectors.service import ConnectionConflictError
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import NotConfiguredError, require

from tai42_channel_slack.settings import slack_settings

logger = logging.getLogger(__name__)

#: The connector whose connections are the workspaces' bots.
CONNECTOR_ID = "slack_bot"

#: The connection's credential field and detail the plugin reads, as the connector declares them.
BOT_TOKEN_FIELD = "bot_token"  # noqa: S105 - the connector's name of the field, no token
BOT_USER_ID_DETAIL = "bot_user_id"

#: Slack's error words that refuse the token itself; every other error says nothing of the credential.
CREDENTIAL_REFUSALS = frozenset({"invalid_auth", "token_revoked", "account_inactive", "token_expired"})

_TOKENS_REVOKED_TEXT = "Slack sent tokens_revoked: the bot's token was revoked in the workspace"


class SlackConnectionOwn(BaseModel):
    """What a workspace's connection sets for itself; what it leaves unset is the installation's."""

    model_config = ConfigDict(extra="forbid")

    media: MediaIngestOwn = Field(
        default_factory=MediaIngestOwn, description="The largest files, and the file types, it receives."
    )


@dataclass(frozen=True)
class SlackBot:
    """One workspace's bot, as its served connection gives it."""

    connection_id: str
    workspace_id: str
    bot_user_id: str
    token: SecretStr
    settings: SlackConnectionOwn = field(default_factory=SlackConnectionOwn)


async def bot_for_workspace(workspace_id: str) -> SlackBot | None:
    """The bot of the connection made for ``workspace_id``; ``None``, logged, where none is served."""
    connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, workspace_id)
    if connection is None:
        logger.warning("slack: workspace %s has no connection", workspace_id)
        return None
    if isinstance(connection, ConnectionRefusal):
        logger.warning("slack: the connection of workspace %s is not served: %s", workspace_id, connection.text)
        return None
    return _bot(connection)


async def bot_for_send(sender_identity: str | None) -> SlackBot:
    """The bot a send goes out as: the workspace ``sender_identity`` names, else the default connection's.

    A connection that does not stand or is not served, and an unset default, raise :class:`ChannelAddressError`.
    """
    if sender_identity is not None:
        connection = await tai42_app.connectors.resolve_by_account(CONNECTOR_ID, sender_identity)
        absent = f"Slack workspace {sender_identity} has no connection"
    else:
        connection_id = _default_connection()
        connection = await tai42_app.connectors.resolve_by_id(connection_id)
        absent = f"CHANNEL_SLACK_DEFAULT_CONNECTION names connection {connection_id}, which does not stand"
    if connection is None:
        raise ChannelAddressError(absent)
    if isinstance(connection, ConnectionRefusal):
        raise ChannelAddressError(connection.text)
    return _bot(connection)


async def write_credential_refusal(bot: SlackBot, error: str) -> None:
    """Write Slack's ``error`` on ``bot``'s connection where it refuses the token; any other error writes nothing."""
    if error in CREDENTIAL_REFUSALS:
        await _write_error(bot.connection_id, error)


async def write_tokens_revoked(workspace_id: str, bot_user_ids: Collection[str]) -> None:
    """Write a ``tokens_revoked`` event on ``workspace_id``'s connection where ``bot_user_ids`` names its bot."""
    bot = await bot_for_workspace(workspace_id)
    if bot is not None and bot.bot_user_id in bot_user_ids:
        await _write_error(bot.connection_id, _TOKENS_REVOKED_TEXT)


async def _write_error(connection_id: str, text: str) -> None:
    try:
        await tai42_app.connectors.write_error(connection_id, text)
    except ConnectionConflictError:
        # A revoked connection takes no write, and already says its credential is gone.
        logger.info("slack: connection %s is revoked; %r is not written on it", connection_id, text)


def _default_connection() -> str:
    try:
        return require(slack_settings().default_connection, "the slack channel", "CHANNEL_SLACK_DEFAULT_CONNECTION")
    except NotConfiguredError as exc:
        raise ChannelAddressError(str(exc)) from exc


def _bot(connection: ResolvedConnection) -> SlackBot:
    if connection.account_identity is None:
        raise ValueError(f"connection {connection.id} names no Slack workspace")
    return SlackBot(
        connection_id=connection.id,
        workspace_id=connection.account_identity,
        bot_user_id=connection.details[BOT_USER_ID_DETAIL],
        token=connection.credential.fields[BOT_TOKEN_FIELD],
        settings=SlackConnectionOwn.model_validate(connection.settings),
    )
