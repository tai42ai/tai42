"""An engine turn's bind: refused with one text where the session's identity or its agent is gone."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.agent_kinds import RuntimeRefused
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.sessions import AGENT_TEMPLATE_KIND, AgentTemplate
from tai42_contract.tools import RetryLevel

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.sessions import template_reach
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor import engine_turns, turn_binds
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.engine_turns import EngineTurnCall, execute_engine_turn
from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.queue import Command

from .conftest import ENGINE_ORIGIN, held_session

pytestmark = pytest.mark.usefixtures("execution_gate_on", "bound_app")

_REFUSAL = "the engine door's identity cannot be bound: its key is disabled"


@pytest.fixture
def holder(ac_env: Any, monkeypatch: pytest.MonkeyPatch) -> Holder:
    """A holder of an idle session opened as the key ``k-open``, which is disabled; nothing on its log."""
    ac_env.add_policy("k-open", scopes=["sessions"], policy_data={"disabled": True, KEY_FINGERPRINT_CLAIM: "fp-open"})

    async def nothing_logged(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(engine_turns, "newest_event", nothing_logged)
    record = SimpleNamespace(key="k-open", owner="usr-alice", state="idle")
    held = held_session(Hold("token-s-1"), record=record)

    async def reread(write: Any = None) -> Any:
        return record

    monkeypatch.setattr(held, "reread", reread)
    return Holder(held, continued=True)


async def test_the_call_is_refused_with_the_bind_s_text_naming_its_cause(holder: Holder) -> None:
    with pytest.raises(RuntimeRefused, match=rf"^{_REFUSAL}$") as refused:
        await holder.runtime.open_turn(ENGINE_ORIGIN, "f-1")
    act_refused = refused.value.__cause__
    assert isinstance(act_refused, ActRefusedError)
    assert isinstance(act_refused.__cause__, IdentityBindError)


async def test_the_execution_leaves_the_command_unapplied_with_the_same_text(
    holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    unapplied: list[tuple[str, str]] = []

    async def opens(*args: Any) -> None:
        return None

    def command_unapplied(command: Command, token: str, code: str, message: str) -> Any:
        async def unapplied_in(write: Any) -> None:
            unapplied.append((code, message))

        return unapplied_in

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        yield SimpleNamespace()

    monkeypatch.setattr(engine_turns, "_refusal", opens)
    monkeypatch.setattr(engine_turns, "command_unapplied", command_unapplied)
    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    command = Command(7, "s-1", "engine_turn", {"frame_id": "f-1"}, datetime.now(UTC), None, None)
    call = EngineTurnCall(engine_epoch=0, answer=asyncio.get_running_loop().create_future())
    holder.engine_turn_calls[command.id] = call

    await execute_engine_turn(holder, command)

    assert unapplied == [("engine_turn_refused", _REFUSAL)]
    with pytest.raises(ActRefusedError, match=rf"^{_REFUSAL}$"):
        call.answer.result()


async def test_a_bind_rebuilt_once_the_agent_is_deleted_refuses_the_act_in_a_held_name_s_words(
    holder: Holder, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def bound(record: Any) -> object:
        return DEPLOYMENT_IDENTITY

    async def no_input(session_id: str, number: int) -> None:
        return None

    async def gone(name: str) -> Any:
        raise RecordOutOfReachError(AGENT_TEMPLATE_KIND, name)

    monkeypatch.setattr(turn_binds, "bound_session_identity", bound)
    monkeypatch.setattr(turn_binds, "input_of_turn", no_input)
    monkeypatch.setattr(template_reach, "stored_template_ownership", gone)
    holder.held.template = AgentTemplate(name="helper", version=1, kind="neutral", instructions="i", tools=["notes"])

    with pytest.raises(ActRefusedError, match=r"^agent helper does not exist \(deleted\)$"):
        await turn_binds.turn_bind(holder, 1)


@pytest.mark.parametrize("level", list(RetryLevel))
async def test_a_turn_s_bind_carries_its_agent_s_retry_choice(
    holder: Holder, monkeypatch: pytest.MonkeyPatch, level: RetryLevel
) -> None:
    async def reaches(template: AgentTemplate, identity: Any) -> list[str]:
        return ["notes"]

    monkeypatch.setattr(turn_binds, "compute_tool_reach", reaches)
    holder.held.template = AgentTemplate(name="helper", version=1, kind="neutral", instructions="i", retry=level)
    bind = await turn_binds.bind_turn(holder, 1, door="engine", identity=DEPLOYMENT_IDENTITY)
    assert bind.retry is level
