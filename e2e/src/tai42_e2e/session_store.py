"""A session's records as the stack's Postgres holds them: the commands written for it, its log of record and its
state, readable while no worker serves."""

from __future__ import annotations

from typing import Any, LiteralString

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_log import event
from tai42_e2e.stack import TaiStack
from tai42_e2e.stack_postgres import connect_stack_postgres
from tai42_e2e_waiting import wait_for_async


def _stored(stack: TaiStack, query: LiteralString, session_id: str, *more: str) -> list[tuple[Any, ...]]:
    """The rows ``query`` reads for the session, and the further parameters ``more``, from the stack's Postgres."""
    res = stack.resources
    with (
        connect_stack_postgres(res) as conn,
        conn.cursor() as cur,
    ):
        cur.execute(query, (session_id, *more))
        return cur.fetchall()


def written_commands(stack: TaiStack, session_id: str) -> list[str]:
    """The kind of every command written for the session, in written order, read from the stack's Postgres."""
    rows = _stored(stack, "SELECT kind FROM session_commands WHERE session_id = %s ORDER BY id", session_id)
    return [str(kind) for (kind,) in rows]


async def wakes_written(stack: TaiStack, session_id: str, count: int = 1) -> None:
    """Return once ``count`` ``wake`` commands were written for the session."""

    async def written() -> bool:
        return written_commands(stack, session_id).count("wake") >= count

    await wait_for_async(
        written, deadline=SESSION_DEADLINE, message=f"session {session_id} never had {count} wake written"
    )


def pending_commands(stack: TaiStack, session_id: str) -> list[tuple[str, dict[str, Any]]]:
    """The kind and payload of each command of the session not done yet, in written order, from the stack's Postgres."""
    query = "SELECT kind, payload FROM session_commands WHERE session_id = %s AND done_at IS NULL ORDER BY id"
    return [(str(kind), dict(payload)) for (kind, payload) in _stored(stack, query, session_id)]


def stored_events(stack: TaiStack, session_id: str) -> list[str]:
    """The name of each event of the session's log of record, in order, read from the stack's Postgres: readable while
    no worker serves."""
    rows = _stored(stack, "SELECT event FROM session_events WHERE session_id = %s ORDER BY seq", session_id)
    return [str(name) for (name,) in rows]


def stored_events_named(stack: TaiStack, session_id: str, name: str) -> list[dict[str, Any]]:
    """The data of each event ``name`` of the session's log of record, in order, read from the stack's Postgres:
    readable once its owner reads nothing."""
    query = "SELECT data FROM session_events WHERE session_id = %s AND event = %s ORDER BY seq"
    return [dict(data) for (data,) in _stored(stack, query, session_id, name)]


def stored_writes(stack: TaiStack, session_id: str) -> list[list[str]]:
    """The names of the session's events of record grouped by the write that logged them (one transaction time
    each), in order, read from the stack's Postgres."""
    rows = _stored(stack, "SELECT at, event FROM session_events WHERE session_id = %s ORDER BY seq", session_id)
    writes: list[list[str]] = []
    last_at: Any = None
    for at, name in rows:
        if not writes or at != last_at:
            writes.append([])
            last_at = at
        writes[-1].append(str(name))
    return writes


async def stored_expiry(stack: TaiStack, session_id: str) -> dict[str, Any]:
    """The data of the session's ``session.expired`` of record once it is written, its state ``expired`` then."""

    async def expired() -> list[dict[str, Any]] | None:
        return stored_events_named(stack, session_id, "session.expired") or None

    (data,) = await wait_for_async(expired, deadline=SESSION_DEADLINE, message=f"session {session_id} never expired")
    assert stored_state(stack, session_id) == "expired"
    return data


def stored_state(stack: TaiStack, session_id: str) -> str:
    """The session's state as the stack's Postgres holds it; the session's row is there."""
    [(stored,)] = _stored(stack, "SELECT state FROM sessions WHERE id = %s", session_id)
    return str(stored)


def stored_holder(stack: TaiStack, session_id: str) -> str | None:
    """The token of the session's hold as the stack's Postgres holds it, a lapsed hold's until the next take; ``None``
    where no worker holds the session."""
    [(holder,)] = _stored(stack, "SELECT holder FROM sessions WHERE id = %s", session_id)
    return None if holder is None else str(holder)


async def _hold_released(stack: TaiStack, session_id: str) -> None:
    """Return once no worker holds the opened session.

    ``session.opened`` is logged before the holder's open is over, and an input sent meanwhile is answered queued. Sent
    after the release it is answered with the turn it starts where its sender takes the hold; the walk of another worker
    may take it first, and the input is then answered queued.
    """

    async def released() -> bool:
        return stored_holder(stack, session_id) is None

    await wait_for_async(released, deadline=SESSION_DEADLINE, message=f"session {session_id} was never released")


async def start_the_first_turn(stack: TaiStack, api: ApiClient, session_id: str, text: str) -> str:
    """Send the opened session its first input; its id, once the log shows turn 1 started.

    The sender is answered that turn, or none where another worker took the input first.
    """
    await _hold_released(stack, session_id)
    sent = await api.post(f"/api/sessions/{session_id}/input", json={"text": text})
    assert sent["turn"] in {1, None}
    assert (await event(api, session_id, "turn.started"))["turn"] == 1
    return str(sent["input_id"])


__all__ = [
    "pending_commands",
    "start_the_first_turn",
    "stored_events",
    "stored_events_named",
    "stored_expiry",
    "stored_holder",
    "stored_state",
    "stored_writes",
    "wakes_written",
    "written_commands",
]
