"""Fixture continuation tool that asks, inside the conversation turn it runs in, which messages wait behind it."""

from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.conversations import current_conversation_turn
from tai42_contract.tools import TOOL_META_PAUSES


@tai42_app.tools.tool(meta={TOOL_META_PAUSES: True})
async def pending_reader(interaction_id: str, ask_result: Any, answered_by: str) -> list[str]:
    """The ids of the messages waiting behind the turn's lead message."""
    turn = current_conversation_turn()
    if turn is None:
        raise RuntimeError("pending_reader ran outside a conversation turn")
    pending = await tai42_app.conversations.pending_messages(after=turn.message_id)
    return [message.message_id for message in pending]
