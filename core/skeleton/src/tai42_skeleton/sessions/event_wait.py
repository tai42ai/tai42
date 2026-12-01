"""A door's wait for the first logged event after a point that ends what it waits for.

The log is read after the point, and the live stream is read in bounded blocks only to end a wait:
a block that brings nothing reads the log again, so an entry the stream's trim passed loses nothing.
A session removed while the wait runs ends it with :class:`LookupError`.
"""

from __future__ import annotations

from collections.abc import Callable

from tai42_skeleton.sessions.log import LoggedEvent, read_events_after
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.streams import events_key, read_stream, stream_position


async def first_event_after(session_id: str, after: int, ends: Callable[[LoggedEvent], bool]) -> LoggedEvent:
    """The first event of the session's log after ``after`` for which ``ends`` holds, waited for."""
    stream = events_key(session_id)
    position = await stream_position(stream)
    while True:
        for event in await read_events_after(session_id, after):
            if ends(event):
                return event
            if event.seq is not None:
                after = event.seq
        entries = await read_stream(stream, position, sessions_settings().stream_block_seconds)
        if entries:
            position = entries[-1][0]
        elif await read_record(session_id) is None:
            raise LookupError(f"session {session_id} does not exist")


__all__ = ["first_event_after"]
