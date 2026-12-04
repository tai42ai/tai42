"""The caller's notifications feed as ``GET /api/notifications`` serves it: the notes naming a text, and one such note
waited for; and a reader's own feed made to refuse every write to it, as a store that fails the write does."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import redis

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack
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


@contextmanager
def feed_writes_refused(stack: TaiStack, identity: str) -> Iterator[None]:
    """Every write landing on ``identity``'s own feed fails while this holds: its key holds a value of another type.

    The key is the sink's ``{INTERACTIONS_KEY_PREFIX}notifications:identity:<identity>``; it is removed on the way
    out, so the feed takes its next write and a reader reads it again."""
    key = f"{stack.config.env['INTERACTIONS_KEY_PREFIX']}notifications:identity:{identity}"
    client = redis.Redis.from_url(stack.resources.redis_url)
    try:
        if client.exists(key):
            raise AssertionError(f"the feed of {identity} already holds records; its writes cannot be made to fail")
        client.set(key, "a value no feed write can push onto")
        yield
    finally:
        client.delete(key)
        client.close()


__all__ = ["feed_writes_refused", "messages_naming", "noted"]
