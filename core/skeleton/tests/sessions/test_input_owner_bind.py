"""An input whose owner's account can no longer be bound: its command is left ``owner_unbound`` and the session fails,
both with the input door's one bind text."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.turns import execute_input
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.queue import Command

from .conftest import held_session

pytestmark = pytest.mark.usefixtures("execution_gate_on", "bound_app")

_UNBOUND = "the api door's identity cannot be bound: its principal is disabled"


async def test_an_input_whose_owner_is_disabled_fails_the_session_with_its_door_s_bind_text(
    ac_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ac_env.add_policy("usr-alice", scopes=["sessions"], policy_data={"disabled": True})
    row = InputRecord("in-1", "s-1", datetime.now(UTC), "hi", [], "api", None, None, None)
    record = SimpleNamespace(owner="usr-alice", key=None)
    written: list[tuple[str, str, str]] = []

    async def read_input(input_id: str) -> InputRecord:
        return row

    async def read_held_record(session_id: str) -> Any:
        return record

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        yield SimpleNamespace()

    def command_unapplied(command: Command, token: str, code: str, message: str, *, done: bool) -> Any:
        async def unapplied(write: Any) -> None:
            written.append(("unapplied", code, message))

        return unapplied

    async def fail_session(held: Any, code: str, message: str, ending: Any) -> None:
        written.append(("failed", code, message))

    monkeypatch.setattr(turns, "read_input", read_input)
    monkeypatch.setattr(turns, "has_ended", lambda record, now: False)
    monkeypatch.setattr(turns, "command_unapplied", command_unapplied)
    monkeypatch.setattr(turns, "fail_session", fail_session)
    monkeypatch.setattr(turns, "answer_started", lambda command_id, number: None)
    monkeypatch.setattr(held_module, "read_held_record", read_held_record)
    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    holder = Holder(held_session(Hold("token-s-1"), record=record), continued=True)
    command = Command(7, "s-1", "input", {"input_id": "in-1"}, datetime.now(UTC), None, None)

    await execute_input(holder, command)

    assert written == [("unapplied", "owner_unbound", _UNBOUND), ("failed", "input_failed", _UNBOUND)]
