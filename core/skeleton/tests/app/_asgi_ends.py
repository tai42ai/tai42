"""The server's two ends of an ASGI call for an app that must not use them."""

from __future__ import annotations

from starlette.types import Message


async def unread() -> Message:
    """A ``receive`` no app under test calls."""
    raise AssertionError("the app read the request")


async def unsent(message: Message) -> None:
    """A ``send`` no app under test calls."""
    raise AssertionError(f"the app sent {message['type']}")
