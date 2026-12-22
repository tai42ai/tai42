"""Whether the participant sent the turn a reply answers.

The platform's own lines speak of "your message", so they are owed only on such a turn. An operator's hand send and a
send record answer no turn, an event has no human sender, and a turn a session's engine opened answers nothing the
participant sent.
"""

from __future__ import annotations

from typing import Literal

from tai42_skeleton.conversations.models import ConversationRecord


def participant_sent_turn(*, inbound_kind: Literal["message", "event"], engine_originated: bool) -> bool:
    """Whether the participant sent the turn of ``inbound_kind``; ``engine_originated`` where a session's engine did."""
    return inbound_kind == "message" and not engine_originated


def answers_participant_turn(record: ConversationRecord) -> bool:
    """Whether ``record`` carries the reply to a turn the participant sent."""
    if record.operator_send or record.sent_by is not None:
        return False
    return participant_sent_turn(inbound_kind=record.inbound_kind, engine_originated=record.engine_originated)


__all__ = ["answers_participant_turn", "participant_sent_turn"]
