"""The one crossing from the platform into a channel when a delivered question ends.

An end before the question's deadline that is not the channel's own forwarded reply owes the channel
that delivered it one settle, written in the store's write that ended the question.
:func:`complete_owed_settle` completes it once the delivery has reported its exit, so the settle
never precedes the reservation it releases; it is called by the door that ended the question, by the
delivery's own exit and by the reaper's settle leg. The skeleton knows no channel's keys: it hands
over only the interaction id, the address and sending identity the delivery carried and the end.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tai42_contract.channels import ChannelSettlement

from tai42_skeleton.channels.registry import resolve_channel

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from tai42_skeleton.interactions.store import InteractionStore, SettleDue

logger = logging.getLogger(__name__)


async def complete_owed_settle(r: Redis, store: InteractionStore, interaction_id: str) -> bool:
    """Complete the settle ``interaction_id``'s end owes its delivering channel; whether this call completed it.

    Nothing owed is no completion. A settle past its deadline is cleared without a call: the hold
    lapsed with the deadline — at WARNING where the delivery never reported its exit. A delivery
    that has not reported its exit leaves the record to that exit. Otherwise the channel is told
    and the record cleared: the completion. A channel fault — an unresolvable channel name, the
    channel's own raise — is logged and leaves the record standing:
    the caller's result is correct without the settle, because the record owns it and the reaper's
    settle leg redelivers it. A fault of the store itself raises.
    """
    owed = await store.read_settle_due(r, interaction_id)
    if owed is None:
        return False
    over = await store.delivery_over(r, interaction_id)
    if int(datetime.now(UTC).timestamp() * 1000) >= owed.deadline_ms:
        await store.clear_settle_due(r, interaction_id)
        if over:
            logger.info(
                "the %s settle of interaction %s passed its deadline; the channel's hold lapsed with it",
                owed.channel,
                interaction_id,
            )
        else:
            logger.warning(
                "the %s settle of interaction %s passed its deadline and its delivery never reported its exit; "
                "the hold lapses with the deadline",
                owed.channel,
                interaction_id,
            )
        return False
    if not over:
        return False
    try:
        await _call_settle(owed)
    except Exception:
        logger.exception(
            "settling the %s delivery of interaction %s failed (attempt %d); the settle stays owed",
            owed.channel,
            interaction_id,
            owed.attempts,
        )
        return False
    await store.clear_settle_due(r, interaction_id)
    return True


async def _call_settle(owed: SettleDue) -> None:
    """Tell the channel that delivered ``owed``'s question how it ended.

    A channel with no ``settle`` member keeps nothing to release.
    """
    settle = getattr(resolve_channel(owed.channel), "settle", None)
    if settle is None:
        return
    await settle(
        ChannelSettlement(
            interaction_id=owed.interaction_id,
            recipient=owed.recipient,
            sender_identity=owed.sender_identity,
            timeout_at=datetime.fromtimestamp(owed.deadline_ms / 1000, UTC),
            end=owed.end,
        )
    )
    logger.info("settled the %s delivery of interaction %s: %s", owed.channel, owed.interaction_id, owed.end)
