"""A session as the sessions doors read it: its detail waited for a state, its compute, its row in the sessions index
and the rows a record's fire opened, and a turn's row in the runs index."""

from __future__ import annotations

from typing import Any

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.runs_index import row_of
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.waiting import wait_for_async


async def state(
    api: ApiClient, session_id: str, wanted: str, *, compute: str | None = None, deadline: float = SESSION_DEADLINE
) -> dict[str, Any]:
    """The session's detail once it reads ``wanted``, and its compute ``compute`` where one is given, waited for up to
    ``deadline`` seconds."""

    async def reached() -> dict[str, Any] | None:
        detail = await api.get(f"/api/sessions/{session_id}")
        return detail if detail["state"] == wanted and compute in (None, detail["compute"]) else None

    outcome = wanted if compute is None else f"{wanted} with its compute {compute}"
    return await wait_for_async(reached, deadline=deadline, message=f"session {session_id} never reached {outcome}")


async def turn_row(api: ApiClient, session_id: str, number: int, *, ended: bool = False) -> dict[str, Any]:
    """Turn ``number``'s row of the session in the runs index, once it is listed and, with ``ended``, once it records
    the turn's end."""
    return await row_of(api, f"turn-{session_id}-{number}", ended=ended)


async def turn_row_connections(api: ApiClient, session_id: str) -> list[dict[str, Any]]:
    """The ``connections`` turn 1's run row records."""
    return list((await turn_row(api, session_id, 1)).get("connections") or [])


async def listed_row(api: ApiClient, session_id: str) -> dict[str, Any]:
    """The session's one row as the sessions index lists it, apart from its detail."""
    [row] = [row for row in (await api.get("/api/sessions"))["items"] if row["id"] == session_id]
    return row


async def session_compute(api: ApiClient, session_id: str) -> str:
    """The session's compute as its detail reads it."""
    return str((await api.get(f"/api/sessions/{session_id}"))["compute"])


def opened_by(row: dict[str, Any], kind: str, name: str) -> bool:
    """Whether the session ``row``'s ``origin`` names the ``kind`` record ``name`` as the one whose fire opened it."""
    return (row.get("origin") or {}).get("record") == {"kind": kind, "name": name}


async def record_opened_rows(api: ApiClient, kind: str, name: str, count: int = 1) -> list[dict[str, Any]]:
    """The listed rows of the caller's sessions the ``kind`` record ``name`` opened, once ``count`` are listed."""

    async def listed() -> list[dict[str, Any]] | None:
        rows = [row for row in (await api.get("/api/sessions"))["items"] if opened_by(row, kind, name)]
        return rows if len(rows) >= count else None

    return await wait_for_async(
        listed, deadline=SESSION_DEADLINE, message=f"{kind} {name} never opened {count} session(s)"
    )


__all__ = [
    "listed_row",
    "opened_by",
    "record_opened_rows",
    "session_compute",
    "state",
    "turn_row",
    "turn_row_connections",
]
