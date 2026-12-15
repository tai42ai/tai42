"""The sending identity of the conversation the running work answers, for a send it makes to that conversation."""

from __future__ import annotations

from tai42_contract.conversations import door_channel
from tai42_contract.tools import get_run_delivery

from tai42_skeleton.conversations.address import canonical_address
from tai42_skeleton.states.context import current_state_context


async def conversation_sender_identity(channel: str, recipient: str | None) -> str | None:
    """The identity a send on ``channel`` to ``recipient`` goes from when it is a send into the run's conversation.

    When ``channel`` and ``recipient`` are the channel and participant address the running work
    answers (:func:`_answered`), the send goes from that conversation's own identity, exactly as
    the answer does. Any other send — outside a conversation, on another channel, to another
    address — returns ``None``: the channel resolves its own default. A conversation whose route
    or record cannot be resolved raises, as the answer's delivery does.
    """
    if recipient is None:
        return None
    answered = await _answered()
    if answered is None:
        return None
    answered_channel, address, our_identity = answered
    if answered_channel != channel or our_identity is None:
        return None
    if canonical_address(address) != canonical_address(recipient):
        return None
    return our_identity


async def _answered() -> tuple[str | None, str, str | None] | None:
    """The channel, participant address and own identity of the conversation the running work answers, or ``None``.

    An act of a session answers the address its turn came through. A conversation's tool turn binds
    the conversation completion tool on the run's delivery address and carries the conversation's
    thread on its state context; every resume of the run restores both, so it answers where its late
    reply goes (:func:`resolve_completion_target`).
    """
    # Deferred: the turn package imports the channel layer, which the interactions and notify
    # modules calling this sit under.
    from tai42_skeleton.conversations.turn.completion_delivery import (
        DELIVER_TOOL_COMPLETION_NAME,
        resolve_completion_target,
    )
    from tai42_skeleton.interactions.session_ask import current_session_asker

    asker = current_session_asker()
    if asker is not None:
        return await asker.answered_address()
    delivery = get_run_delivery()
    context = current_state_context()
    if delivery is None or delivery.tool != DELIVER_TOOL_COMPLETION_NAME or context is None or context.thread is None:
        return None
    route, client_address = await resolve_completion_target(context.thread)
    return door_channel(route.door), client_address, route.our_identity
