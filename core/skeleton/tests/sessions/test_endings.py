"""The ends of a session: when an ended one is removed, and the owner's notice of a shutdown that failed after it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.sessions import AgentTemplate

from tai42_skeleton.sessions.actor import endings as endings_module
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.endings import shutdown_engine_between_turns
from tai42_skeleton.sessions.actor.failure import nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession, Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.retention import retention_seconds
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


def _held_with_own(retention: int | None, record: Any = None) -> HeldSession:
    """A held session whose template sets ``retention`` of its own."""
    held = held_session(Hold("t-1"), record=record)
    held.template = AgentTemplate(
        name="assistant", version=1, kind="scripted", instructions="be brief", retention_seconds=retention
    )
    return held


@pytest.mark.parametrize("own", [60, 10**9])
def test_a_template_s_own_retention_wins_below_and_above_the_installation_s(own: int) -> None:
    assert retention_seconds(_held_with_own(own)) == own


def test_a_template_with_no_retention_takes_the_installation_s() -> None:
    assert retention_seconds(_held_with_own(None)) == sessions_settings().retention_seconds


def test_a_session_held_without_its_agent_s_template_takes_the_installation_s_retention() -> None:
    held = held_session(Hold("t-1"))
    held.template = None
    assert retention_seconds(held) == sessions_settings().retention_seconds


@pytest.mark.parametrize("own", [None, 60])
async def test_a_between_turn_shutdown_failure_on_a_session_ended_by_its_deadline_names_the_removal_the_expire_writes(
    monkeypatch: pytest.MonkeyPatch, own: int | None
) -> None:
    expires_at = datetime.now(UTC) - timedelta(seconds=90)
    record = SimpleNamespace(id="s-1", agent="assistant", owner="alice", removal_at=None, expires_at=expires_at)
    holder = Holder(_held_with_own(own, record))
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

    removal_at = expires_at + timedelta(seconds=own or sessions_settings().retention_seconds)
    assert notices == [
        "Your session s-1 (assistant) has ended; its engine's shutdown failed: boom. "
        f"Its disks are kept as they are until {removal_at.isoformat()}, or until you close it."
    ]
    assert events == ["kind.shutdown_failed"]
