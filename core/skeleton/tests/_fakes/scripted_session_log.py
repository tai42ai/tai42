"""A session's log as a run's read of a turn meets it: what stood as the read began, then what each wait brought."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from tai42_skeleton.operations.sessions import turn_wait
from tai42_skeleton.sessions.log import LoggedEvent


def logged(seq: int, name: str, *, turn: int = 1, **data: Any) -> LoggedEvent:
    """The event ``name`` of ``turn`` of the session ``s1``."""
    return LoggedEvent("s1", seq, turn, datetime.now(UTC), name, data)


def script_session_log(monkeypatch: pytest.MonkeyPatch, *batches: list[LoggedEvent]) -> None:
    """Serve ``batches`` to each read of a turn of ``s1``: the first as it begins, one more at each of its waits."""

    async def reached(*args: Any, **kwargs: Any) -> None:
        return None

    async def wait_on_session_log(
        session_id: str, read: Callable[[], Awaitable[Any]], *, bound_seconds: float | None = None
    ) -> Any:
        held.clear()
        for batch in batches:
            held.extend(batch)
            if (answer := await read()) is not None:
                return answer
        raise AssertionError("the read answered nothing by the end of the scripted log")

    async def read_events(session_id: str, input_id: str, turn: int | None, after: int, *, limit: int) -> Any:
        return [event for event in held if event.seq is not None and event.seq > after]

    held: list[LoggedEvent] = []
    monkeypatch.setattr(turn_wait, "reached_session", reached)
    monkeypatch.setattr(turn_wait, "_reached_input", reached)
    monkeypatch.setattr(turn_wait, "wait_on_session_log", wait_on_session_log)
    monkeypatch.setattr(turn_wait, "read_input_events_after", read_events)


__all__ = ["logged", "script_session_log"]
