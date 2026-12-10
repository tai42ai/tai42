"""The sending identity of the conversation the running work answers, for a send it makes to that conversation."""

from __future__ import annotations

from tai42_contract.tools import get_run_delivery

from tai42_skeleton.conversations.address import canonical_address


async def conversation_sender_identity(channel: str, recipient: str | None) -> str | None:
    """The identity a send on ``channel`` to ``recipient`` goes from when it is a send into the run's conversation.

    A conversation turn binds one of the conversation completion tools with the turn's thread on
    the run's delivery address, and every resume of the run restores it. When the running work
    is such a turn and ``channel`` and ``recipient`` are the channel and participant address its
    reply goes to (:func:`resolve_completion_target`), the send goes from the route's
    ``our_identity``, exactly as the reply does. Any other send — outside a conversation turn, on
    another channel, to another address — returns ``None``: the channel resolves its own default.
    A thread whose route or record cannot be resolved raises, as the reply's delivery does.
    """
    # Deferred: the turn package imports the channel layer, which the interactions and notify
    # modules calling this sit under.
    from tai42_skeleton.conversations.turn.completion_delivery import (
        COMPLETION_TOOL_NAME,
        DELIVER_TOOL_COMPLETION_NAME,
        resolve_completion_target,
    )

    delivery = get_run_delivery()
    if recipient is None or delivery is None or delivery.thread_id is None:
        return None
    if delivery.tool not in (COMPLETION_TOOL_NAME, DELIVER_TOOL_COMPLETION_NAME):
        return None
    route, client_address = await resolve_completion_target(delivery.thread_id)
    if route.channel != channel or route.our_identity is None:
        return None
    if canonical_address(client_address) != canonical_address(recipient):
        return None
    return route.our_identity
