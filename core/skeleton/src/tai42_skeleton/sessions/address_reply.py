"""A session's reply to an address of a conversation route, and the one sender that carries it.

The conversations bridge carries a reply to its route; the app sets that sender when it is built, so a reply sent
before it is set is an error.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class SessionReply:
    """One reply of a session to ``address`` on the route ``route_name``.

    ``reply_id`` keys its record: one id per thing it answers. ``text`` is the session's text, ``None`` for the
    catalogue's ``line``. ``engine_originated`` marks the reply of a turn its engine opened. ``turn_message_id``
    names the route's record of the message whose turn ``session_id`` wrote this text in; a line and an engine's
    turn's reply name none.
    """

    reply_id: str
    route_name: str
    address: str
    text: str | None
    line: Literal["unavailable", "error"] | None = None
    engine_originated: bool = False
    session_id: str | None = None
    turn_message_id: str | None = None

    def __post_init__(self) -> None:
        """A reply carries the session's text or a catalogue line, never both."""
        if (self.text is None) == (self.line is None):
            raise ValueError("a session reply carries its text or a catalogue line, exactly one")
        if (self.session_id is None) != (self.turn_message_id is None):
            raise ValueError("a session reply names the turn it answers and its session together, or neither")
        if self.turn_message_id is not None and self.text is None:
            raise ValueError("a catalogue line names no turn")


AddressReplySender = Callable[[SessionReply], Awaitable[None]]

_sender: AddressReplySender | None = None


def set_address_reply_sender(sender: AddressReplySender) -> None:
    """Make ``sender`` the one that carries every session's reply to its route."""
    global _sender
    _sender = sender


async def send_address_reply(reply: SessionReply) -> None:
    """Send ``reply`` through the sender the app set."""
    if _sender is None:
        raise RuntimeError(f"session reply {reply.reply_id} has no sender: the app that sets it was not built")
    await _sender(reply)


__all__ = ["AddressReplySender", "SessionReply", "send_address_reply", "set_address_reply_sender"]
