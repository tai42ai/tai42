"""The names of the logged events that end a session ask: the one list every writer and reader of an ask's end takes."""

from __future__ import annotations

from typing import Final

ASK_ANSWERED_EVENT: Final = "ask.answered"
ASK_EXPIRED_EVENT: Final = "ask.expired"
ASK_WITHDRAWN_EVENT: Final = "ask.withdrawn"

ASK_END_EVENTS: Final = (ASK_ANSWERED_EVENT, ASK_EXPIRED_EVENT, ASK_WITHDRAWN_EVENT)

__all__ = ["ASK_ANSWERED_EVENT", "ASK_END_EVENTS", "ASK_EXPIRED_EVENT", "ASK_WITHDRAWN_EVENT"]
