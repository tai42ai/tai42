"""The one crossing from the platform into a channel when a delivered question ends.

Every end that is not the channel's own forwarded reply calls :func:`settle_channel_delivery` once
it is committed, so the channel that delivered the question releases what it kept for it and
settles what its medium shows of it, through the channel's optional ``settle`` member. The one
end that calls nothing is the inbox listing's prune of a sync question past its deadline: every
hold a channel keeps lapses with the question's deadline, so nothing is left to settle. The
skeleton knows no channel's keys: it hands over only the interaction id, the address the
delivery carried and the end.
"""

from __future__ import annotations

import logging

from tai42_contract.channels import ChannelSettlement, SettlementEnd

from tai42_skeleton.channels.registry import resolve_channel

logger = logging.getLogger(__name__)


async def settle_channel_delivery(
    *, channel: str | None, recipient: str | None, interaction_id: str, end: SettlementEnd
) -> None:
    """Tell the channel that delivered ``interaction_id`` that the question ended with ``end``.

    ``channel`` ``None`` means the question surfaced in the inbox only, so no channel holds
    anything. A named channel resolves loudly (an unknown name is a ``ValueError``); a channel
    that declares no ``settle`` member keeps and shows nothing of a question. Any raise — the
    resolution or the channel's own fault — propagates to the caller.
    """
    if channel is None:
        return
    channel_obj = resolve_channel(channel)
    settle = getattr(channel_obj, "settle", None)
    if settle is None:
        return
    await settle(ChannelSettlement(interaction_id=interaction_id, recipient=recipient, end=end))
    logger.info("settled the %s delivery of interaction %s: %s", channel, interaction_id, end)
