"""A door's wait on a session's log: the log read, and read again each time it may hold more, until a read answers.

The live stream's position is taken before the log is first read, and the stream is read in bounded blocks only to
end a wait: a block that brings a logged event reads the log again, and so does a block that brings nothing, so an
entry the stream's trim passed loses nothing; a block that brings live-only entries alone (``message.delta``) reads
nothing. A session removed while the wait runs ends it with :class:`WaitSessionRemovedError`; a bounded wait whose
bound passed ends with :class:`WaitBoundPassedError`.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable

from tai42_skeleton.sessions.log import READ_LIMIT, LoggedEvent, read_events_after
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.streams import events_key, read_stream, stream_position


class WaitBoundPassedError(Exception):
    """A bounded wait on a session's log reached its bound with no read answering."""


class WaitSessionRemovedError(Exception):
    """The session whose log the wait is on was removed while the wait ran."""


async def wait_on_session_log[T](
    session_id: str, read: Callable[[], Awaitable[T | None]], *, bound_seconds: float | None = None
) -> T:
    """``read``'s first answer that is not ``None``: read at once, then again each time the log may hold more."""
    stream = events_key(session_id)
    position = await stream_position(stream)
    deadline = None if bound_seconds is None else time.monotonic() + bound_seconds
    block_seconds = sessions_settings().stream_block_seconds
    while (answer := await read()) is None:
        logged = False
        while not logged:
            block = block_seconds
            if deadline is not None:
                block = min(block, deadline - time.monotonic())
                if block <= 0:
                    raise WaitBoundPassedError(
                        f"the wait on session {session_id} passed its bound of {bound_seconds} seconds"
                    )
            position, logged = await _stream_block(session_id, stream, position, block)
    return answer


async def _stream_block(session_id: str, stream: str, position: str, block: float) -> tuple[str, bool]:
    """One bounded block on the live stream: the position after it, and whether the log may hold more."""
    entries = await read_stream(stream, position, block)
    if not entries:
        if await read_record(session_id) is None:
            raise WaitSessionRemovedError(f"session {session_id} does not exist")
        return position, True
    return entries[-1][0], any(not fields.get("delta") for _, fields in entries)


async def first_event_after(session_id: str, after: int, ends: Callable[[LoggedEvent], bool]) -> LoggedEvent:
    """The first event of the session's log after ``after`` for which ``ends`` holds, waited for."""

    async def read() -> LoggedEvent | None:
        nonlocal after
        while True:
            events = await read_events_after(session_id, after, limit=READ_LIMIT)
            for event in events:
                if ends(event):
                    return event
                if event.seq is not None:
                    after = event.seq
            if len(events) < READ_LIMIT:
                return None

    return await wait_on_session_log(session_id, read)


__all__ = ["WaitBoundPassedError", "WaitSessionRemovedError", "first_event_after", "wait_on_session_log"]
