"""The replies of one conversation for a place that may draw none: nothing is read until the first one is drawn."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from tai42_contract.conversations import ResolvedReplyTexts, door_channel
from tai42_contract.interactions import InteractionRequest, InteractionState

from tai42_skeleton.channels.registry import resolve_channel
from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.reply_texts import conversation_reply_texts, resolved_reply_texts

logger = logging.getLogger(__name__)


def built_in_text(code: str, **tokens: str | float) -> str:
    """The built-in text of the platform's reply ``code``."""
    return resolved_reply_texts(None, ()).text(code, **tokens)


class DrawnReplies:
    """The replies ``read`` gives, read at the first one drawn and kept; the built-in ones with no ``read``.

    A reply is never lost for its words: a read that fails is logged and gives the built-in texts.
    """

    def __init__(self, read: Callable[[], Awaitable[ResolvedReplyTexts]] | None = None) -> None:
        """Hold what reads the replies."""
        self._read = read
        self._texts: ResolvedReplyTexts | None = None

    async def texts(self) -> ResolvedReplyTexts:
        """The replies, read once."""
        if self._texts is None:
            self._texts = await self._first_read()
        return self._texts

    async def text(self, code: str, **tokens: str | float) -> str:
        """The text of the reply ``code`` as the person reads it."""
        return (await self.texts()).text(code, **tokens)

    async def _first_read(self) -> ResolvedReplyTexts:
        if self._read is not None:
            try:
                return await self._read()
            except Exception:
                logger.exception(
                    "conversations: a conversation's reply texts could not be read; its replies take the built-in ones"
                )
        return resolved_reply_texts(None, ())


def conversation_replies(
    channel: str, our_identity: str, client_address: str, *, inbound_locale: str | None
) -> DrawnReplies:
    """The replies of the conversation ``client_address`` has with ``our_identity`` on ``channel``.

    ``inbound_locale`` is the language hint of the message the replies answer.
    """

    async def read() -> ResolvedReplyTexts:
        return await conversation_reply_texts(
            channel=channel, our_identity=our_identity, client_address=client_address, inbound_locale=inbound_locale
        )

    return DrawnReplies(read)


def request_replies(request: InteractionRequest, *, inbound_locale: str | None) -> DrawnReplies:
    """The replies of the conversation a question was sent into; the built-in ones where no channel carried it.

    ``inbound_locale`` is the language hint of what the person sent, ``None`` where it carried none.
    """
    channel = request.channel
    if channel is None:
        return DrawnReplies()

    async def read() -> ResolvedReplyTexts:
        target = await resolve_channel(channel).resolve_address(request.recipient, request.sender_identity)
        return await conversation_reply_texts(
            channel=channel,
            our_identity=target.our_identity,
            client_address=target.address,
            inbound_locale=inbound_locale,
        )

    return DrawnReplies(read)


def question_replies(
    interaction_id: str, state: InteractionState | None, *, inbound_locale: str | None
) -> DrawnReplies:
    """The replies of :func:`request_replies`, read off the question's send record where no ``state`` is held."""
    if state is not None:
        return request_replies(state.request, inbound_locale=inbound_locale)

    async def read() -> ResolvedReplyTexts:
        manager = cache.get_conversations_manager()
        record = (await manager.records.ask_send_record(interaction_id))[1] if manager.durable else None
        channel = None if record is None else door_channel(record.door)
        if record is None or channel is None:
            return resolved_reply_texts(None, ())
        return await conversation_reply_texts(
            channel=channel,
            our_identity=record.our_identity,
            client_address=record.client_address,
            inbound_locale=inbound_locale,
        )

    return DrawnReplies(read)


__all__ = ["DrawnReplies", "built_in_text", "conversation_replies", "question_replies", "request_replies"]
