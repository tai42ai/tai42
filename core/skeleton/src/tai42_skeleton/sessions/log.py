"""The session's event log of record: the event's shape, its insert under the record's row lock, its reads.

``seq`` is taken from the record's ``event_seq`` in the insert's transaction, so two writers of one
session's log serialise on its row and the log is totally ordered per session.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, LiteralString

from psycopg import sql
from psycopg.abc import QueryNoTemplate
from tai42_contract.agent_kinds import KIND_EVENT_NAMES
from tai42_kit.clients.impl.postgres import Json

from tai42_skeleton.sessions.ask_end_events import ASK_END_EVENTS
from tai42_skeleton.sessions.store import sessions_read

#: The most events one read of the log brings.
READ_LIMIT: Final = 500

#: The live-only events: the live stream carries them and the log holds none.
LIVE_ONLY_EVENTS: Final = frozenset({"message.delta", "reasoning.delta"})

_NEXT_SEQ_SQL: Final = "UPDATE sessions SET event_seq = event_seq + 1 WHERE id = %s RETURNING event_seq"

_INSERT_SQL: Final = (
    "INSERT INTO session_events (session_id, seq, turn, event, data, frame_id, work_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING at"
)

_COLUMNS: Final = sql.SQL("session_id, seq, turn, at, event, data, frame_id, work_id")

_AFTER_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND seq > %s ORDER BY seq LIMIT %s"
).format(columns=_COLUMNS)

# An input's events and, once its turn is known, that turn's: the input's own carry its id, as its turn's start does.
_INPUT_AFTER_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND seq > %s "
    "AND (turn = %s OR data ->> 'input_id' = %s) ORDER BY seq LIMIT %s"
).format(columns=_COLUMNS)

_HOLDS_SQL: Final = "SELECT 1 FROM session_events WHERE session_id = %s AND seq = %s"

_NEWEST_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND event = %s "
    "AND (%s::text IS NULL OR frame_id = %s) AND (%s::int IS NULL OR (turn = %s AND work_id IS NULL)) "
    "ORDER BY seq DESC LIMIT 1"
).format(columns=_COLUMNS)

# A turn's own newest ``error`` that fails it: none of its works'.
_TURN_FAILURE_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND event = 'error' "
    "AND turn = %s AND work_id IS NULL AND data -> 'fails_turn' = 'true'::jsonb ORDER BY seq DESC LIMIT 1"
).format(columns=_COLUMNS)

# A turn's own ``message.final`` events, oldest first: none of its works'.
_TURN_FINALS_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND event = 'message.final' "
    "AND turn = %s AND work_id IS NULL ORDER BY seq"
).format(columns=_COLUMNS)

# The ``input.dropped`` of one input.
_INPUT_DROPPED_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND event = 'input.dropped' "
    "AND data ->> 'input_id' = %s ORDER BY seq LIMIT 1"
).format(columns=_COLUMNS)

# The newest ``turn.started`` where no ``turn.ended`` of its turn follows it.
_OPEN_TURN_SQL: Final = sql.SQL(
    "WITH started AS (SELECT {columns} FROM session_events "
    "WHERE session_id = %s AND event = 'turn.started' ORDER BY seq DESC LIMIT 1) "
    "SELECT {columns} FROM started WHERE NOT EXISTS (SELECT 1 FROM session_events ended "
    "WHERE ended.session_id = started.session_id AND ended.event = 'turn.ended' AND ended.turn = started.turn "
    "AND ended.seq > started.seq)"
).format(columns=_COLUMNS)

_KIND_EVENTS: Final = sql.SQL("({names})").format(names=sql.SQL(", ").join(map(sql.Literal, sorted(KIND_EVENT_NAMES))))

_NEWEST_FRAME_SQL: Final = sql.SQL(
    "SELECT frame_id FROM session_events WHERE session_id = %s AND frame_id IS NOT NULL "
    "AND event IN {events} ORDER BY seq DESC LIMIT 1"
).format(events=_KIND_EVENTS)

_BRIDGE_RESULT_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s "
    "AND event = 'bridge.result' AND data ->> 'call_id' = %s ORDER BY seq DESC LIMIT 1"
).format(columns=_COLUMNS)

_UNANSWERED_CALLS_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events made "
    "WHERE session_id = %s AND event = 'bridge.call' AND NOT EXISTS (SELECT 1 FROM session_events answered "
    "WHERE answered.session_id = made.session_id AND answered.event = 'bridge.result' "
    "AND answered.data ->> 'call_id' = made.data ->> 'call_id') ORDER BY seq"
).format(columns=_COLUMNS)

# An ask's end: answered, expired or withdrawn. It is logged under the ask's own turn, so it is read from that turn's
# events alone.
_ASK_ENDS: Final = sql.SQL("({names})").format(names=sql.SQL(", ").join(map(sql.Literal, ASK_END_EVENTS)))

_ASK_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s "
    "AND event = 'ask' AND data ->> 'ask_id' = %s ORDER BY seq LIMIT 1"
).format(columns=_COLUMNS)

_ASK_END_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s AND turn = %s "
    "AND event IN {ends} AND data ->> 'ask_id' = %s ORDER BY seq LIMIT 1"
).format(columns=_COLUMNS, ends=_ASK_ENDS)


def _pending_asks_of(scope: LiteralString) -> sql.Composed:
    """Every pending ask of ``scope``: an ``ask`` event of it with no end of its ``ask_id``."""
    return sql.SQL(
        "SELECT {columns} FROM session_events asked "
        "WHERE {scope} AND event = 'ask' AND NOT EXISTS (SELECT 1 FROM session_events ended "
        "WHERE ended.session_id = asked.session_id AND ended.turn = asked.turn AND ended.event IN {ends} "
        "AND ended.data ->> 'ask_id' = asked.data ->> 'ask_id') ORDER BY seq"
    ).format(columns=_COLUMNS, scope=sql.SQL(scope), ends=_ASK_ENDS)


_PENDING_ASKS_SQL: Final = _pending_asks_of("session_id = %s")

_PENDING_TURN_ASKS_SQL: Final = _pending_asks_of("session_id = %s AND turn = %s")

# The asks whose end the log holds and whose ``answer`` command is taken and not done: written, not yet handed.
_UNHANDED_ASKS_SQL: Final = (
    "SELECT asked.session_id, asked.seq, asked.turn, asked.at, asked.event, asked.data, asked.frame_id, asked.work_id "
    "FROM session_events asked JOIN session_commands answer ON answer.session_id = asked.session_id "
    "AND answer.kind = 'answer' AND answer.payload ->> 'ask_id' = asked.data ->> 'ask_id' "
    "AND answer.taken_at IS NOT NULL AND answer.done_at IS NULL "
    "WHERE asked.session_id = %s AND asked.event = 'ask' ORDER BY asked.seq"
)

_REWIND_DROPPING_SQL: Final = sql.SQL(
    "SELECT {columns} FROM session_events WHERE session_id = %s "
    "AND event = 'session.rewound' AND seq > %s AND (data ->> 'turn')::int <= %s ORDER BY seq LIMIT 1"
).format(columns=_COLUMNS)


@dataclass(frozen=True, slots=True)
class LoggedEvent:
    """One event of a session's log, ``seq`` its id; a live-only event's ``seq`` is ``None``.

    ``work_id`` is the open work the event belongs to, ``None`` on a turn's own events and the session's.
    """

    session_id: str
    seq: int | None
    turn: int
    at: datetime
    event: str
    data: dict[str, Any]
    frame_id: str | None = None
    work_id: str | None = None

    def frame(self) -> dict[str, Any]:
        """The event as its readers receive it."""
        body: dict[str, Any] = {
            "seq": self.seq,
            "session_id": self.session_id,
            "turn": self.turn,
            "at": self.at.isoformat(),
            "event": self.event,
            "data": self.data,
        }
        if self.frame_id is not None:
            body["frame_id"] = self.frame_id
        if self.work_id is not None:
            body["work_id"] = self.work_id
        return body


def _event_of(row: Sequence[Any]) -> LoggedEvent:
    session_id, seq, turn, at, event, data, frame_id, work_id = row
    return LoggedEvent(session_id, int(seq), int(turn), at, event, dict(data), frame_id, work_id)


async def insert_event(
    conn: Any,
    session_id: str,
    turn: int,
    event: str,
    data: dict[str, Any],
    *,
    frame_id: str | None,
    work_id: str | None,
) -> LoggedEvent:
    """Insert one event in ``conn``'s transaction under the next ``seq`` of the session's log."""
    cursor = await conn.execute(_NEXT_SEQ_SQL, (session_id,))
    row = await cursor.fetchone()
    if row is None:
        raise LookupError(f"session {session_id} does not exist")
    seq = int(row[0])
    cursor = await conn.execute(_INSERT_SQL, (session_id, seq, turn, event, Json(data), frame_id, work_id))
    (at,) = await cursor.fetchone()
    return LoggedEvent(session_id, seq, turn, at, event, data, frame_id, work_id)


async def read_events_after(session_id: str, after: int, *, limit: int = READ_LIMIT) -> list[LoggedEvent]:
    """The log's events after ``seq`` ``after``, oldest first, at most ``limit``."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_AFTER_SQL, (session_id, after, limit))
        return [_event_of(row) for row in await cursor.fetchall()]


async def read_input_events_after(
    session_id: str, input_id: str, turn: int | None, after: int, *, limit: int = READ_LIMIT
) -> list[LoggedEvent]:
    """The input ``input_id``'s events after ``seq`` ``after`` and its turn ``turn``'s, oldest first, at most ``limit``.

    ``turn`` ``None`` reads the input's own events alone, its turn's ``turn.started`` among them.
    """
    async with sessions_read() as conn:
        cursor = await conn.execute(_INPUT_AFTER_SQL, (session_id, after, turn, input_id, limit))
        return [_event_of(row) for row in await cursor.fetchall()]


async def _first(statement: QueryNoTemplate, params: Sequence[Any]) -> Sequence[Any] | None:
    async with sessions_read() as conn:
        cursor = await conn.execute(statement, params)
        return await cursor.fetchone()


async def _first_event(statement: QueryNoTemplate, params: Sequence[Any]) -> LoggedEvent | None:
    row = await _first(statement, params)
    return None if row is None else _event_of(row)


async def newest_event(
    session_id: str, event: str, *, frame_id: str | None = None, turn: int | None = None
) -> LoggedEvent | None:
    """The newest ``event`` of the session's log, of ``frame_id`` and the turn ``turn``'s own where given, or ``None``.

    A turn's own events are those of its number with no ``work_id``.
    """
    return await _first_event(_NEWEST_SQL, (session_id, event, frame_id, frame_id, turn, turn))


async def newest_turn_failure(session_id: str, turn: int) -> LoggedEvent | None:
    """The newest of the turn ``turn``'s own ``error`` events that fails it, or ``None`` where none does."""
    return await _first_event(_TURN_FAILURE_SQL, (session_id, turn))


async def open_turn_started(session_id: str) -> LoggedEvent | None:
    """The ``turn.started`` of the turn the log holds open: the newest, where no ``turn.ended`` of it follows."""
    return await _first_event(_OPEN_TURN_SQL, (session_id,))


async def newest_frame_id(session_id: str) -> str | None:
    """The newest ``frame_id`` among the kind's events, which the kind writes in its frames' order.

    The platform's rows that carry a frame, an ``ask`` and an engine turn's ``turn.started``, are written beside
    them, in no order with them.
    """
    row = await _first(_NEWEST_FRAME_SQL, (session_id,))
    return None if row is None else str(row[0])


async def bridge_result_of(session_id: str, call_id: str) -> LoggedEvent | None:
    """The newest ``bridge.result`` of the call ``call_id``, or ``None`` where the log answers it with none."""
    return await _first_event(_BRIDGE_RESULT_SQL, (session_id, call_id))


async def unanswered_bridge_calls(session_id: str) -> list[LoggedEvent]:
    """Every ``bridge.call`` the log holds no ``bridge.result`` of, oldest first."""
    async with sessions_read() as conn:
        cursor = await conn.execute(_UNANSWERED_CALLS_SQL, (session_id,))
        return [_event_of(row) for row in await cursor.fetchall()]


async def _events(statement: QueryNoTemplate, params: Sequence[Any], conn: Any | None) -> list[LoggedEvent]:
    """The events ``statement`` selects, read in ``conn``'s transaction where one is given."""
    if conn is not None:
        cursor = await conn.execute(statement, params)
        return [_event_of(row) for row in await cursor.fetchall()]
    async with sessions_read() as read:
        cursor = await read.execute(statement, params)
        return [_event_of(row) for row in await cursor.fetchall()]


async def turn_finals(session_id: str, turn: int) -> list[LoggedEvent]:
    """Turn ``turn``'s own ``message.final`` events, oldest first; none of its works'."""
    return await _events(_TURN_FINALS_SQL, (session_id, turn), None)


async def turn_stopped_before_kind(session_id: str, turn: int) -> bool:
    """Whether the log holds turn ``turn`` ended by a stop that came before its kind ran on its input."""
    ended = await newest_event(session_id, "turn.ended", turn=turn)
    return ended is not None and ended.data.get("stopped_before_kind") is True


async def input_dropped(session_id: str, input_id: str) -> LoggedEvent | None:
    """The ``input.dropped`` of ``input_id``, or ``None`` where the log holds none."""
    return next(iter(await _events(_INPUT_DROPPED_SQL, (session_id, input_id), None)), None)


async def ask_raised(session_id: str, ask_id: str, *, conn: Any | None = None) -> LoggedEvent | None:
    """The ``ask`` event of ``ask_id``, or ``None`` where the log holds none."""
    return next(iter(await _events(_ASK_SQL, (session_id, ask_id), conn)), None)


async def ask_ended(asked: LoggedEvent, *, conn: Any | None = None) -> LoggedEvent | None:
    """The end of ``asked`` the log holds — ``ask.answered``, ``ask.expired`` or ``ask.withdrawn`` — or ``None``."""
    params = (asked.session_id, asked.turn, str(asked.data["ask_id"]))
    return next(iter(await _events(_ASK_END_SQL, params, conn)), None)


async def pending_asks(session_id: str) -> list[LoggedEvent]:
    """The ``ask`` event of every ask the log holds no end of, oldest first."""
    return await _events(_PENDING_ASKS_SQL, (session_id,), None)


async def pending_turn_asks(session_id: str, turn: int, *, conn: Any) -> list[LoggedEvent]:
    """The ``ask`` event of every ask raised under ``turn`` the log holds no end of, oldest first, read in ``conn``.

    The turn's own asks, its works' and its calls' among them.
    """
    return await _events(_PENDING_TURN_ASKS_SQL, (session_id, turn), conn)


async def unhanded_asks(session_id: str) -> list[LoggedEvent]:
    """The ``ask`` event of every ask whose end the log holds and whose ``answer`` command is taken and not done."""
    return await _events(_UNHANDED_ASKS_SQL, (session_id,), None)


async def rewind_dropping(started: LoggedEvent) -> LoggedEvent | None:
    """The first ``session.rewound`` after the ``turn.started`` ``started`` whose point is at or before its turn."""
    return await _first_event(_REWIND_DROPPING_SQL, (started.session_id, started.seq, started.turn))


async def log_holds(session_id: str, seq: int) -> bool:
    """Whether the session's log holds the event ``seq``."""
    return await _first(_HOLDS_SQL, (session_id, seq)) is not None


__all__ = [
    "LIVE_ONLY_EVENTS",
    "READ_LIMIT",
    "LoggedEvent",
    "ask_ended",
    "ask_raised",
    "bridge_result_of",
    "input_dropped",
    "insert_event",
    "log_holds",
    "newest_event",
    "newest_frame_id",
    "open_turn_started",
    "pending_asks",
    "pending_turn_asks",
    "read_events_after",
    "read_input_events_after",
    "rewind_dropping",
    "turn_finals",
    "turn_stopped_before_kind",
    "unanswered_bridge_calls",
    "unhanded_asks",
]
