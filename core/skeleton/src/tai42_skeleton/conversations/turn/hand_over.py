"""A turn's hand-over to its target, written on the route's record of the message: its stamp and its take-back.

The stamp reads the record ``target_action`` ``"started"`` for the unseen read's target, with the ids the read left
pending and, by record and role, the lines it listed and those it left out as handed already; a later read of that
target stops there and hands none of those lines again. A take-back removes the stamp, so the message and the lines
are owed to the target's next turn.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import MemoryAppended
from tai42_skeleton.conversations.turn_handing import TurnHanding

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tai42_contract.agent_kinds import MemoryRole

    from tai42_skeleton.conversations.turn.unseen import ThreadUnseen

logger = logging.getLogger(__name__)


async def hand_turn(message_id: str, unseen: ThreadUnseen, pending: Sequence[str]) -> None:
    """Stamp ``message_id``'s record as handed to ``unseen``'s target with ``unseen``'s ``projected`` lines.

    ``pending`` are the ids the turn's read left waiting. A record that is gone raises.
    """
    lines: dict[str, list[MemoryRole]] = {}
    for record_id, role in unseen.projected:
        lines.setdefault(record_id, []).append(role)
    kind, name = unseen.target
    stamp = MemoryAppended(target_kind=kind, target_name=name, lines=lines) if lines else None
    await cache.get_conversations_manager().records.mark_turn_handed(
        message_id, TurnHanding(target=unseen.target, unseen_pending=list(pending), memory_appended=stamp)
    )


async def take_back_turn(message_id: str) -> None:
    """Take back the stamp on ``message_id``'s record; a record that is gone hands nothing again."""
    if not await cache.get_conversations_manager().records.take_back_turn_handed(message_id):
        logger.warning(
            "conversations: record %s is gone, so the handing of its message is not taken back",
            message_id,
        )


__all__ = ["hand_turn", "take_back_turn"]
