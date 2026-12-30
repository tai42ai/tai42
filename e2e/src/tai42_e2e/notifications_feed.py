"""The caller's notifications feed as ``GET /api/notifications`` serves it: the notes naming a text, and one such note
waited for; the one telling of an account's end; a principal's own feed as the sink's store holds it, for a principal no
caller reads as; and a reader's own feed, or the deployment-wide one, made to refuse every write to it, as a store that
fails the write does."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Literal, cast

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


async def end_told(reader: ApiClient, ended_name: str, act: Literal["disabled", "removed"], *, deadline: float) -> str:
    """The one note of the end ``act`` of the account ``ended_name`` on ``reader``'s feed, waited for."""
    opening = f"{ended_name}'s account was {act}."

    async def landed() -> list[str]:
        listing = (await reader.get("/api/notifications"))["notifications"]
        return [note["message"] for note in listing if note["message"].startswith(opening)]

    (message,) = await wait_for_async(landed, deadline=deadline, message=f"nobody was told {opening!r}")
    return message


def _feed_key(stack: TaiStack, suffix: str) -> str:
    return f"{stack.config.env['INTERACTIONS_KEY_PREFIX']}{suffix}"


def identity_feed(stack: TaiStack, identity: str) -> list[dict[str, Any]]:
    """The records ``identity``'s own feed holds, newest first, read from the sink's store."""
    client = redis.Redis.from_url(stack.resources.redis_url)
    try:
        raw = cast(list[bytes], client.lrange(_feed_key(stack, f"notifications:identity:{identity}"), 0, -1))
    finally:
        client.close()
    return [json.loads(entry) for entry in raw]


@contextmanager
def _writes_refused(stack: TaiStack, suffix: str) -> Iterator[None]:
    """Every write landing on the sink's feed ``{INTERACTIONS_KEY_PREFIX}<suffix>`` fails while this holds: its key
    holds a value of another type. The records it held wait under another key and are put back on the way out, so
    the feed takes its next write and its readers read it as it was."""
    key = _feed_key(stack, suffix)
    aside = f"{key}:held-aside"
    client = redis.Redis.from_url(stack.resources.redis_url)
    try:
        held = bool(client.exists(key))
        if held:
            client.rename(key, aside)
        try:
            client.set(key, "a value no feed write can push onto")
            yield
        finally:
            client.delete(key)
            if held:
                client.rename(aside, key)
    finally:
        client.close()


@contextmanager
def feed_writes_refused(stack: TaiStack, identity: str) -> Iterator[None]:
    """Every write landing on ``identity``'s own feed fails while this holds."""
    with _writes_refused(stack, f"notifications:identity:{identity}"):
        yield


@contextmanager
def deployment_feed_writes_refused(stack: TaiStack) -> Iterator[None]:
    """Every write landing on the deployment-wide feed fails while this holds."""
    with _writes_refused(stack, "notifications:feed"):
        yield


__all__ = [
    "deployment_feed_writes_refused",
    "end_told",
    "feed_writes_refused",
    "identity_feed",
    "messages_naming",
    "noted",
]
