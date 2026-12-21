"""A model call that pauses under a unit of work it does not own: what the unit has staged is saved before the pause is
recorded, so a write made after the pause is answered stands past the unit's commit."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.states import StateContext, StateSubject, WriteOrigin

from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.tools import API_TOOLS_DOOR
from tai42_skeleton.states.context import state_context

from ..._fakes.scripted_chat import answer
from ._rig import DURABLE, Rig, asking_tool, rig_bound

pytestmark = pytest.mark.usefixtures("door_context")

_THREAD_KEY = thread_key(DURABLE, stored_thread_name("alice", "t"))

_SUBJECT = StateSubject(target_kind="agent", target_name="relay", kind="thread", key="t-1")


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, probe_state_facet: StatesFacet) -> Iterator[Rig]:
    with rig_bound(monkeypatch, states=probe_state_facet) as bound:
        yield bound


async def _set(states: StatesFacet, value: str) -> None:
    ops = [{"op": "set", "path": ["n"], "value": value}]
    await states.apply("probe-state", _SUBJECT, ops, op_id=None, origin=WriteOrigin(consumer="run"))


async def _value(states: StatesFacet) -> Any:
    record = await states.read("probe-state", _SUBJECT)
    return None if record is None else record.data["n"]


async def _set_elsewhere(states: StatesFacet, value: str) -> None:
    """Write ``value`` from a root of execution of its own, which holds no unit."""

    async def _entered() -> None:
        with state_context(StateContext(door=API_TOOLS_DOOR.name, candidates=None, thread=None)):
            await _set(states, value)

    await spawn_root_task(_entered())


async def _call_that_asks(rig: Rig) -> Any:
    rig.tools.add(asking_tool("q1"))
    rig.script(answer(tool_calls=[{"id": "c1", "name": "ask", "args": {}}]))
    return await rig.call(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])


async def test_a_write_after_the_answer_stands_past_the_commit_of_the_unit_the_call_paused_under(
    rig: Rig, probe_state_facet: StatesFacet
) -> None:
    states = probe_state_facet
    async with states.open_unit() as unit:
        await _set(states, "before the pause")
        assert isinstance(await _call_that_asks(rig), SuspendedInteraction)
        rig.script(answer("blue it is"))
        assert await resume_model_call("q1", "blue") == "blue it is"
        await _set_elsewhere(states, "after the answer")
        await unit.commit()

    assert await _value(states) == "after the answer"


async def test_a_call_that_pauses_again_saves_the_unit_it_pauses_under(
    rig: Rig, probe_state_facet: StatesFacet
) -> None:
    states = probe_state_facet
    assert isinstance(await _call_that_asks(rig), SuspendedInteraction)
    rig.tools.add(asking_tool("q2"))
    rig.script(answer(tool_calls=[{"id": "c2", "name": "ask", "args": {}}]))
    async with states.open_unit() as unit:
        await _set(states, "before the second pause")
        paused = await resume_model_call("q1", "blue")
        assert isinstance(paused, SuspendedInteraction)
        assert paused.interaction_ids == ["q2"]
        await _set_elsewhere(states, "after the second pause")
        await unit.commit()

    assert await _value(states) == "after the second pause"


async def test_a_call_whose_units_save_fails_leaves_no_pause(
    rig: Rig, probe_state_facet: StatesFacet, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = probe_state_facet

    async def _refused(**_row: Any) -> int:
        raise ConnectionError("the store is out of reach")

    monkeypatch.setattr(states._app._states_service._store, "outbox_insert", _refused)
    async with states.open_unit():
        await _set(states, "before the pause")
        with pytest.raises(ConnectionError, match="out of reach"):
            await _call_that_asks(rig)

    assert await pause_index().live_steps(_THREAD_KEY) == []
