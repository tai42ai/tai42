"""The replies a person reads on this channel, in the texts their conversation sets."""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.conversations import ResolvedReplyTexts

from tai42_channel_whatsapp.channel_door import CHANNEL_NAME


async def conversation_texts(phone_number_id: str | None, wa_id: str | None) -> ResolvedReplyTexts:
    """The replies of the conversation ``wa_id`` has with ``phone_number_id``, the built-in ones for neither."""
    return await tai42_app.conversations.reply_texts(
        channel=CHANNEL_NAME, our_identity=phone_number_id, client_address=wa_id, inbound_locale=None
    )
