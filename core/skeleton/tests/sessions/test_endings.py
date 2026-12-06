"""The ends of a session: the owner's notice of a shutdown that failed after the session ended."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.sessions.actor import endings as endings_module
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.endings import shutdown_engine_between_turns
from tai42_skeleton.sessions.actor.failure import nothing_more
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.settings import sessions_settings

from .conftest import held_session


class _Write:
    """A fenced write that records the events it appends."""

    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def append(
        self, session_id: str, turn: int, event: str, data: dict[str, Any], *, work_id: str | None = None
    ) -> None:
        self._events.append(event)


async def test_a_between_turn_shutdown_failure_on_a_session_ended_by_its_deadline_names_the_removal_the_expire_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expires_at = datetime.now(UTC) - timedelta(seconds=90)
    record = SimpleNamespace(id="s-1", agent="assistant", owner="alice", removal_at=None, expires_at=expires_at)
    holder = Holder(held_session(Hold("t-1"), record=record))
    notices: list[str] = []
    events: list[str] = []

    async def shutdown_engine(held: Any, runtime: Any) -> str:
        return "boom"

    async def write_kind_failure(held: Any, write: Any, code: str, cause: str, ending: Any) -> bool:
        return False

    async def record_notification(text: str, **fields: Any) -> None:
        notices.append(text)

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[_Write]:
        yield _Write(events)

    monkeypatch.setattr(endings_module, "shutdown_engine", shutdown_engine)
    monkeypatch.setattr(endings_module, "write_kind_failure", write_kind_failure)
    monkeypatch.setattr(endings_module, "record_notification", record_notification)
    monkeypatch.setattr(held_module, "fenced_write", fenced_write)

    assert await shutdown_engine_between_turns(holder, nothing_more) is True

    removal_at = expires_at + timedelta(seconds=sessions_settings().retention_seconds)
    assert notices == [
        "Your session s-1 (assistant) has ended; its engine's shutdown failed: boom. "
        f"Its disks are kept as they are until {removal_at.isoformat()}, or until you close it."
    ]
    assert events == ["kind.shutdown_failed"]
