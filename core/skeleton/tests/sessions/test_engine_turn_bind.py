"""An engine turn whose session identity cannot be rebuilt: its call and its execution refuse with one text."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.agent_kinds import SessionRuntimeRefusedError

from tai42_skeleton.sessions.actor import engine_turns
from tai42_skeleton.sessions.actor.engine_turns import EngineTurnCall, execute_engine_turn, open_engine_turn
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.queue import Command

from .conftest import ENGINE_ORIGIN, held_session

pytestmark = pytest.mark.usefixtures("execution_gate_on", "bound_app")

_REFUSAL = "the engine door's identity cannot be bound: its key is disabled"


@pytest.fixture
def holder(ac_env: Any, monkeypatch: pytest.MonkeyPatch) -> Holder:
    """A holder of a session opened as the key ``k-open``, which is disabled; nothing on its log."""
    ac_env.add_policy("k-open", scopes=["sessions"], policy_data={"disabled": True, KEY_FINGERPRINT_CLAIM: "fp-open"})

    async def nothing_logged(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(engine_turns, "newest_event", nothing_logged)
    record = SimpleNamespace(key="k-open", owner="usr-alice")
    return Holder(held_session(Hold("token-s-1"), record=record), continued=True)


async def test_the_call_is_refused_with_the_bind_s_text_naming_its_cause(holder: Holder) -> None:
    with pytest.raises(SessionRuntimeRefusedError, match=rf"^{_REFUSAL}$"):
        await open_engine_turn(holder, ENGINE_ORIGIN, "f-1")


async def test_the_execution_leaves_the_command_unapplied_with_the_same_text(
    holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    unapplied: list[tuple[str, str]] = []

    async def opens(*args: Any) -> None:
        return None

    async def leave_unapplied(held: Any, command: Command, code: str, message: str) -> None:
        unapplied.append((code, message))

    monkeypatch.setattr(engine_turns, "_refusal", opens)
    monkeypatch.setattr(engine_turns, "leave_unapplied", leave_unapplied)
    command = Command(7, "s-1", "engine_turn", {"frame_id": "f-1"}, datetime.now(UTC), None, None)
    call = EngineTurnCall(engine_epoch=0, answer=asyncio.get_running_loop().create_future())
    holder.engine_turn_calls[command.id] = call

    await execute_engine_turn(holder, command)

    assert unapplied == [("engine_turn_refused", _REFUSAL)]
    with pytest.raises(SessionRuntimeRefusedError, match=rf"^{_REFUSAL}$"):
        call.answer.result()
