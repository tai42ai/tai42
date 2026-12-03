"""The caller's notifications feed as ``GET /api/notifications`` serves it: the notes naming a text, and one such note
waited for."""

from __future__ import annotations

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.waiting import wait_for_async


async def messages_naming(api: ApiClient, text: str) -> list[str]:
    """The messages of the feed's notes that name ``text``."""
    feed = (await api.get("/api/notifications"))["notifications"]
    return [note["message"] for note in feed if text in note["message"]]


async def noted(api: ApiClient, text: str, *, deadline: float = 10.0) -> None:
    """Wait until a note of the feed names ``text``."""

    async def named() -> list[str]:
        return await messages_naming(api, text)

    await wait_for_async(named, deadline=deadline, message=f"no note of the caller's feed names {text}")


__all__ = ["messages_naming", "noted"]
