"""A session's two Redis streams: the live stream its readers join and the commands' wake stream.

Both are fan-outs, never stores: trimmed by count, every read of the facts is of Postgres, and an
entry the trim passed loses nothing. An entry of the live stream carries the event's frame; a live-only
event's carries the ``seq`` of the newest logged event when it was sent.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, Final

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient, blocking_read_settings

from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.settings import sessions_settings

#: The position before every entry of a stream.
STREAM_START: Final = "0-0"


def events_key(session_id: str) -> str:
    """The key of the session's live stream."""
    return f"tai42:session:{session_id}:events"


def commands_key(session_id: str) -> str:
    """The key of the session's commands' wake stream."""
    return f"tai42:session:{session_id}:commands"


@asynccontextmanager
async def _redis() -> AsyncIterator[Any]:
    async with client_ctx(RedisClient, sessions_settings().redis) as redis:
        yield redis


@asynccontextmanager
async def _blocking_redis() -> AsyncIterator[Any]:
    async with client_ctx(RedisClient, blocking_read_settings(sessions_settings().redis), fresh=True) as redis:
        yield redis


async def publish_events(session_id: str, events: Sequence[LoggedEvent]) -> None:
    """Add each logged event to the session's live stream, in its log's order."""
    if not events:
        return
    maxlen = sessions_settings().stream_maxlen
    async with _redis() as redis:
        pipe = redis.pipeline(transaction=False)
        for event in events:
            pipe.xadd(
                events_key(session_id),
                {"seq": str(event.seq), "frame": json.dumps(event.frame())},
                maxlen=maxlen,
                approximate=True,
            )
        await pipe.execute()


async def publish_delta(event: LoggedEvent, newest_seq: int) -> None:
    """Add a live-only event to the session's live stream, behind the log's ``newest_seq``."""
    async with _redis() as redis:
        await redis.xadd(
            events_key(event.session_id),
            {"seq": str(newest_seq), "delta": "1", "frame": json.dumps(event.frame())},
            maxlen=sessions_settings().stream_maxlen,
            approximate=True,
        )


async def wake_holder(session_id: str, command_id: int) -> None:
    """Add a command's wake entry to the session's wake stream."""
    async with _redis() as redis:
        await redis.xadd(
            commands_key(session_id),
            {"command": str(command_id)},
            maxlen=sessions_settings().stream_maxlen,
            approximate=True,
        )


async def stream_position(key: str) -> str:
    """The id of the newest entry of the stream ``key``, or :data:`STREAM_START` where it holds none."""
    async with _redis() as redis:
        newest = await redis.xrevrange(key, count=1)
    return newest[0][0] if newest else STREAM_START


async def stream_moved_past(key: str, position: str) -> bool:
    """Whether the stream's trim has passed ``position``: its oldest entry is later than the one after it."""
    async with _redis() as redis:
        oldest = await redis.xrange(key, count=1)
    if not oldest or position == STREAM_START:
        return False
    return _id_after(oldest[0][0], position) and not await _holds(key, position)


async def _holds(key: str, position: str) -> bool:
    async with _redis() as redis:
        return bool(await redis.xrange(key, min=position, max=position, count=1))


def _id_after(first: str, second: str) -> bool:
    a_ms, a_seq = (int(part) for part in first.split("-"))
    b_ms, b_seq = (int(part) for part in second.split("-"))
    return (a_ms, a_seq) > (b_ms, b_seq)


async def read_stream(key: str, position: str, block_seconds: float) -> list[tuple[str, dict[str, str]]]:
    """The entries of ``key`` after ``position``, blocking at most ``block_seconds`` for one."""
    async with _blocking_redis() as redis:
        answer = await redis.xread({key: position}, block=max(1, int(block_seconds * 1000)), count=500)
    if not answer:
        return []
    _, entries = answer[0]
    return list(entries)


async def delete_session_streams(session_id: str) -> None:
    """Delete both streams of a session; deleting streams already gone is no error."""
    async with _redis() as redis:
        await redis.delete(events_key(session_id), commands_key(session_id))


__all__ = [
    "STREAM_START",
    "commands_key",
    "delete_session_streams",
    "events_key",
    "publish_delta",
    "publish_events",
    "read_stream",
    "stream_moved_past",
    "stream_position",
    "wake_holder",
]
