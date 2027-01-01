"""The replies a person reads in a Slack conversation that no sender wrote, read at the moment one is shown."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.conversations import ResolvedReplyTexts

from tai42_channel_slack.channel_door import CHANNEL_NAME


async def conversation_replies(workspace_id: str | None, conversation: str) -> ResolvedReplyTexts:
    """The replies of ``conversation`` with the bot of ``workspace_id``; the built-in ones where Slack names none."""
    return await tai42_app.conversations.reply_texts(
        channel=CHANNEL_NAME, our_identity=workspace_id, client_address=conversation, inbound_locale=None
    )
