"""The ``state_conversation_language`` builtin: a run states the language its conversation is held in.

The statement is kept on one thread from the moment of the call, whatever the run answers or how it
ends: the platform's fixed replies on that thread try the newest statement first. The languages a turn
hands its target are set when the turn starts. A run that states nothing changes nothing.

Authorization fence: a plain builtin takes the capability path — no per-call scope check — so its
reach is bounded by manifest exposure (a deployment opts the module in through a ``tools[].module``
row) plus its refusals: with no address it states the language of the conversation the act is in and
raises where the act is in none; with one, the channel refuses a recipient it would not send to.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.language import acting_thread, conversation_thread


@tai42_app.tools.tool(tags={"conversations"})
async def state_conversation_language(
    locale: str, channel: str | None = None, recipient: str | None = None
) -> dict[str, str]:
    """State the language a conversation is held in.

    From this call on the platform's fixed replies on the conversation's thread try that language
    first. A newer statement on the thread replaces it, so state the language when it is known and
    again when it changes; stating the same one again is harmless.

    The conversation is the current one. A statement belongs to one thread, and linking or unlinking
    a channel can move the participant to another. A run that is in no conversation, and writes to
    someone with ``notify_user``, names the conversation by the same ``channel`` and ``recipient``.

    Args:
        locale: The language as a BCP 47 tag (e.g. ``de`` or ``pt-BR``).
        channel: The channel of the conversation, given together with ``recipient``.
        recipient: The participant's address on ``channel``.

    Returns:
        ``{"locale": <the tag in its canonical spelling>}``.

    Raises:
        InvalidLocaleError: ``locale`` is not a well-formed BCP 47 tag.
        ValueError: Only one of ``channel`` and ``recipient`` is given, or neither is and the run is in no
            conversation.
        ChannelAddressError: ``channel`` does not send to ``recipient``.
        LookupError: No conversation route serves the address.
        CompletionDeliveryError: The run is a resumed one whose conversation cannot be placed: its route is gone.
    """
    if channel is not None and recipient is not None:
        thread_id = await conversation_thread(channel, recipient)
    elif channel is None and recipient is None:
        thread_id = await acting_thread()
    else:
        raise ValueError("channel and recipient name a conversation together: give both or neither")
    return {"locale": await cache.get_conversations_manager().records.set_thread_locale(thread_id, locale)}
