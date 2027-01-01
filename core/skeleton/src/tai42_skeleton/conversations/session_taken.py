"""The input a session took a route's message as: its id, and what the message's record says of it."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.turn.outcome import _SilentOutcome

#: The namespace of the ids a route's messages are delivered as: one record, one input.
_MESSAGE_INPUTS: Final = uuid.UUID("5d8f0c1e-6a43-4b8e-9a0b-2f6c7e31d4a9")


def _input_id(record: ConversationRecord) -> str:
    return str(uuid.uuid5(_MESSAGE_INPUTS, record.message_id))


@dataclass(frozen=True, slots=True)
class SessionTaken:
    """A message ``session_id`` took as its input ``input_id``: the session answers the sender."""

    session_id: str
    input_id: str

    @property
    def outcome(self) -> _SilentOutcome:
        """The route turn's outcome: silent, its reply the session's later replies."""
        return _SilentOutcome(
            reply_pending=True, note=f"delivered to session {self.session_id} as input {self.input_id}"
        )


def delivered_input(record: ConversationRecord) -> SessionTaken | None:
    """The session input ``record``'s completed turn delivered its message as, else ``None``."""
    if not record.reply_pending or record.target_kind != "session" or record.target_name is None:
        return None
    return SessionTaken(record.target_name, _input_id(record))
