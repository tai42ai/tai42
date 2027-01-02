"""The read door of the replies a conversation route may word: each code with its built-in text."""

from __future__ import annotations

from tai42_contract.conversations import CONVERSATION_DOOR_RULE, conversation_door_kind, door_channel

from tai42_skeleton.channels.registry import declared_reply_texts, resolve_channel
from tai42_skeleton.conversations.reply_codes import PLATFORM_REPLY_TEXTS
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.reference_check import RegistryReference, assert_references_resolve
from tai42_skeleton.operations.response_models.conversations import ConversationReplyCodes


@operation(
    summary="List the replies a conversation route may word",
    tags=["conversations"],
    errors=[BadRequestError],
    response_model=ConversationReplyCodes,
)
async def list_conversation_reply_codes(door: str | None = None) -> ConversationReplyCodes:
    """The codes a route on ``door`` may set in its ``reply_texts``, each with its built-in text.

    ``platform`` holds the platform's own, admitted on every door; ``channel`` those the channel of a
    ``channel:<name>`` door declares, empty on any other door and where no ``door`` is given. Each names when
    a person reads it, its English ``default``, the ``{token}`` marks a text may carry (``tokens``) and must
    carry (``required_tokens``), and, for a reply that counts, the ``plural_token`` whose number picks among
    its plural forms. A ``door`` of neither kind, or of a channel no plugin registered, is a 400.
    """
    if door is not None and conversation_door_kind(door) is None:
        raise BadRequestError(CONVERSATION_DOOR_RULE)
    channel = None if door is None else door_channel(door)
    if channel is not None:
        await assert_references_resolve([RegistryReference("route channel", channel, "channel")])
    return ConversationReplyCodes(
        platform=list(PLATFORM_REPLY_TEXTS.values()),
        channel=[] if channel is None else list(declared_reply_texts(resolve_channel(channel))),
    )
