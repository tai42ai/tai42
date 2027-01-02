"""The attach: the session's log replayed, then the live stream joined, nothing lost and nothing sent twice.

The stream's position is taken first, then the log replayed from the start or after
``Last-Event-ID``; the stream is read from the position, each event sent where its ``seq`` is above
the last one sent, each delta unless the message it belongs to has ended on this connection: its
``message.final``, its turn's ``turn.ended`` for the turn's own message, its work's ``background.finished`` or
``background.lost`` for a work's, or the session's end, sent before it. Every read blocks for at most
``TAI_SESSIONS_STREAM_BLOCK_SECONDS``; one that brought nothing reads the log after the last ``seq``
sent and sends the ``: keepalive`` comment. A position the trim passed replays the log again. An
attach to a ``closed`` session replays and ends.
A restricted key reads the events of the turns whose row's ``key`` it is, its inputs' echoes and the
session's own events.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Final

from starlette.requests import Request
from tai42_contract.sessions import SessionRecord

from tai42_skeleton.access_control.user import restricted_identity
from tai42_skeleton.app.admission import mark_current_request_drain_exempt
from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.log import LoggedEvent, log_holds, read_events_after
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.streams import events_key, read_stream, stream_moved_past, stream_position

#: The comment frame an empty stream block sends: no event and no ``id``.
KEEPALIVE_FRAME: Final = ": keepalive\n\n"

_KEY_INPUTS_SQL: Final = "SELECT input_id FROM session_inputs WHERE session_id = %s AND key = %s"


class AttachRefusedError(Exception):
    """A ``Last-Event-ID`` the attach cannot resume from; never a fall-back to the tail."""

    def __init__(self, status: int, message: str) -> None:
        """Carry the refusal's status and its text."""
        super().__init__(message)
        self.status = status
        self.message = message


async def parse_last_event_id(session_id: str, raw: str | None) -> int:
    """The ``seq`` to replay after: ``0`` without the header; a malformed or unknown one refused."""
    if raw is None:
        return 0
    try:
        seq = int(raw.strip())
    except ValueError as exc:
        raise AttachRefusedError(400, "Last-Event-ID is not a sequence number") from exc
    if seq < 0:
        raise AttachRefusedError(400, "Last-Event-ID is not a sequence number")
    if seq and not await log_holds(session_id, seq):
        raise AttachRefusedError(409, f"Last-Event-ID {seq} is not in this session's log")
    return seq


def _frame(event: LoggedEvent | dict[str, Any]) -> str:
    body = event.frame() if isinstance(event, LoggedEvent) else event
    lines = [] if body.get("seq") is None else [f"id: {body['seq']}"]
    lines += [f"event: {body['event']}", f"data: {json.dumps(body)}"]
    return "\n".join(lines) + "\n\n"


class _KeyReach:
    """What a restricted key reads of a session: its inputs' echoes, its turns, the session's own events.

    The key's turns are the turn rows whose ``key`` it is, and its inputs the input records whose
    ``key`` it is. A turn's row and an input's record are written in the write that logs its first
    event, so one read after a frame names an unknown turn or input decides it for good: what that
    read does not find the key's is another's.
    """

    def __init__(self, session_id: str, key: str) -> None:
        """Read ``session_id`` as the restricted key ``key``, nothing of it decided yet."""
        self._session_id = session_id
        self._key = key
        self._inputs: set[str] = set()
        self._turns: set[int] = set()
        self._foreign_inputs: set[str] = set()
        self._foreign_turns: set[int] = set()

    async def _refresh(self) -> None:
        async with skeleton_reading(None) as conn:
            cursor = await conn.execute(_KEY_INPUTS_SQL, (self._session_id, self._key))
            self._inputs.update(input_id for (input_id,) in await cursor.fetchall())
        self._turns = await get_run_index_store().session_turns_of_key(self._session_id, self._key)

    async def reads(self, frame: dict[str, Any]) -> bool:
        """Whether the key reads ``frame``."""
        if frame["event"].startswith("input."):
            input_id = frame["data"].get("input_id")
            if input_id not in self._inputs and input_id not in self._foreign_inputs:
                await self._refresh()
                if input_id not in self._inputs:
                    self._foreign_inputs.add(input_id)
            return input_id in self._inputs
        turn = frame["turn"]
        if turn == 0:
            return True
        if turn not in self._turns and turn not in self._foreign_turns:
            await self._refresh()
            if turn not in self._turns:
                self._foreign_turns.add(turn)
        return turn in self._turns


def _message_key(frame: dict[str, Any]) -> tuple[int, str | None]:
    """What a message's deltas, its ``message.final`` and the end of what emits it share: its turn and open work."""
    return int(frame["turn"]), frame.get("work_id")


_SESSION_ENDS: Final = frozenset({"session.failed", "session.closed", "session.expired"})


def _ended_message(frame: dict[str, Any]) -> tuple[int, str | None] | None:
    """The key of the message ``frame`` ends, where it ends one.

    A final ends its own message; ``turn.ended`` the turn's own; a work's ``background.finished`` or
    ``background.lost`` the work's, named in its ``data``.
    """
    event = frame["event"]
    if event in {"message.final", "turn.ended"}:
        return _message_key(frame)
    if event in {"background.finished", "background.lost"}:
        return int(frame["turn"]), str(frame["data"]["work_id"])
    return None


class _Attach:
    """One reader's attach: what it was sent, and the stream position it reads from."""

    def __init__(self, record: SessionRecord, after: int) -> None:
        """Start after ``seq`` ``after`` of ``record``'s log."""
        key = restricted_identity()
        self.session_id = record.id
        self.reach = _KeyReach(record.id, key) if key is not None else None
        self.stream = events_key(record.id)
        self.position = ""
        self.last_sent = after
        #: The ``seq`` of the newest event sent that ended a message, by the message's key.
        self.ended: dict[tuple[int, str | None], int] = {}
        #: The ``seq`` of the session's end sent, ``0`` where none was: it ended every message before it.
        self.session_ended = 0

    async def send(self, frame: dict[str, Any]) -> str | None:
        """The frame the reader receives for ``frame``, or ``None`` where it reads none of it."""
        seq = frame.get("seq")
        if self.reach is not None and not await self.reach.reads(frame):
            if seq is not None:
                self.last_sent = max(self.last_sent, int(seq))
            return None
        if seq is not None:
            self.last_sent = int(seq)
        if frame["event"] in _SESSION_ENDS:
            self.session_ended = self.last_sent
        elif (ended := _ended_message(frame)) is not None:
            self.ended[ended] = self.last_sent
        return _frame(frame)

    async def replay(self) -> AsyncIterator[str]:
        """The log's events after the last one sent."""
        while True:
            events = await read_events_after(self.session_id, self.last_sent)
            if not events:
                return
            for event in events:
                sent = await self.send(event.frame())
                if sent is not None:
                    yield sent

    async def entry(self, fields: dict[str, str]) -> AsyncIterator[str]:
        """The frames one stream entry gives: a delta of a message not ended on this connection, or an event not sent.

        A delta and the event that ends its message are matched by ``turn`` and ``work_id`` alike: a work's final or
        end ends none of the turn's own deltas nor another work's, the turn's end none of a work's, the session's end
        every message's. A delta's ``seq`` is the newest logged event's when it was sent, so the event that ends its
        message has a greater one, and one at or below it ended an earlier message.
        """
        frame = json.loads(fields["frame"])
        seq = int(fields["seq"])
        if fields.get("delta"):
            if max(self.ended.get(_message_key(frame), 0), self.session_ended) <= seq:
                sent = await self.send(frame)
                if sent is not None:
                    yield sent
            return
        if seq > self.last_sent + 1:
            async for replayed in self.replay():
                yield replayed
        if seq > self.last_sent:
            sent = await self.send(frame)
            if sent is not None:
                yield sent

    async def live(self, block: float) -> tuple[list[str], bool]:
        """One read of the live stream: the frames it gives, and whether the attach ends (the session closed)."""
        frames: list[str] = []
        if await stream_moved_past(self.stream, self.position):
            self.position = await stream_position(self.stream)
            frames += [frame async for frame in self.replay()]
            return frames, False
        entries = await read_stream(self.stream, self.position, block)
        if not entries:
            # Read before the replay: the log of a session read closed holds its close already.
            current = await read_record(self.session_id)
            frames += [frame async for frame in self.replay()]
            frames.append(KEEPALIVE_FRAME)
            return frames, current is None or current.state == "closed"
        for entry_id, fields in entries:
            self.position = entry_id
            frames += [frame async for frame in self.entry(fields)]
        return frames, False


async def attach_frames(request: Request, record: SessionRecord, after: int) -> AsyncIterator[str]:
    """The attach's frames: the replay, then the live stream, until the reader leaves or the session is closed.

    A reload's retire does not wait for them.
    """
    mark_current_request_drain_exempt()
    attach = _Attach(record, after)
    attach.position = await stream_position(attach.stream)
    async for frame in attach.replay():
        yield frame
    if record.state == "closed":
        return
    block = sessions_settings().stream_block_seconds
    ended = False
    while not ended and not await request.is_disconnected():
        frames, ended = await attach.live(block)
        for frame in frames:
            yield frame


__all__ = ["KEEPALIVE_FRAME", "AttachRefusedError", "attach_frames", "parse_last_event_id"]
