"""The lead message of the conversation turn in flight."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_contract.conversations import current_conversation_turn

if TYPE_CHECKING:
    from tai42_skeleton.conversations.models import ConversationRecord
    from tai42_skeleton.conversations.records import ConversationRecordStore


async def turn_lead_record(store: ConversationRecordStore) -> ConversationRecord | None:
    """The lead record of the conversation turn in flight; ``None`` outside a turn, or where the record is gone."""
    turn = current_conversation_turn()
    return None if turn is None else await store.get_record(turn.message_id)
