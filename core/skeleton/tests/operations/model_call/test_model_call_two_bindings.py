"""A saved call holding a state binding of its own, started at a door that holds one too: both write once, whether or
not the run paused for an answer on its way, and whether the call is made in place or waited for in the background."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.states import StateAttach, StateBinding, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.interactions.run_completion import apply_deferred_binding
from tai42_skeleton.interactions.visit import visit

from ..._fakes.scripted_chat import answer
from ..._fakes.states_facet_writes import RecordingStatesFacet
from ..._fakes.worker_task_door import serve_task_branches
from ._asking_platform import ALICE, AskingPlatform, ask_call, asking_platform, step, subject_context, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off", "every_preset_has_an_owner")

_SUBJECT = '{target_kind: "agent", target_name: "a", kind: "thread", key: "k"}'


def _writes(state: str, field: str) -> StateBinding:
    """A binding that sets ``field`` of the record of ``state`` to the run's end."""
    program = f'[{{op: "set", path: ["{field}"], value: .}}]'
    return StateBinding(
        states=[
            StateAttach(
                state=state,
                subject_expr=TemplatedText(content=_SUBJECT),
                updates=[StateUpdate(jq=TemplatedText(content=program))],
            )
        ]
    )


class _States(RecordingStatesFacet):
    """``written`` holds each write: the state, the field and the value."""

    def __init__(self) -> None:
        super().__init__()
        self.written: list[tuple[str, str, Any]] = []

    async def enqueue_batch(self, writes: Any, *, on_outcome: Any = ()) -> Any:
        self.written += [(item.state, op["path"][0], op["value"]) for item in writes for op in item.ops]
        return await super().enqueue_batch(writes, on_outcome=on_outcome)


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


@pytest.fixture
def states(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch) -> _States:
    facet = _States()
    facet.patch_onto(platform.app._states_facet, monkeypatch)
    return facet


async def _started_at_a_door(platform: AskingPlatform, name: str, binding: StateBinding) -> None:
    """Start ``name`` at a door that holds ``binding``, as a hook, a schedule and a chat route start their target."""

    async def _start(_extras: Any) -> Any:
        return await platform.app.tools.run_tool(name, {"input": {"text": "which colour?"}})

    with subject_context():
        await visit(
            target_name=name,
            cancel=[],
            resume=[],
            start=_start,
            extras={},
            state_binding=binding,
            binding_owner="alice",
            receives_outcome=False,
        )


async def _saved_call(platform: AskingPlatform, *branches: str) -> None:
    """Register the call ``saved``, with a binding of its own, and its version under each of ``branches``."""
    await platform.app.preset_manager.register(
        "saved",
        "model_call",
        {"tools": ["ask"], "checkpoint_provider": DURABLE, "thread": "saved"},
        [[branch] for branch in branches],
        "The saved call.",
        state_binding=_writes("preset_state", "own"),
        version=1,
    )


@pytest.mark.parametrize("pauses", [False, True], ids=["unpaused", "paused"])
@pytest.mark.parametrize("door_state", ["door_state", "preset_state"], ids=["two states", "one state"])
async def test_the_binding_of_the_door_and_the_saved_call_s_own_both_write(
    platform: AskingPlatform, states: _States, door_state: str, pauses: bool
) -> None:
    await _saved_call(platform)
    if pauses:
        platform.stores.script(step(ask_call("n1")))
        await _started_at_a_door(platform, "saved", _writes(door_state, "door"))
        assert states.written == []
        [question] = await platform.questions()
        platform.stores.script(answer("blue"))
        await platform.answer(question, "blue")
    else:
        platform.stores.script(answer("blue"))
        await _started_at_a_door(platform, "saved", _writes(door_state, "door"))

    assert states.written == [(door_state, "door", "blue"), ("preset_state", "own", "blue")]


@pytest.mark.parametrize("pauses", [False, True], ids=["unpaused", "paused"])
async def test_both_write_where_the_door_starts_the_call_waited_for_in_the_background(
    platform: AskingPlatform, states: _States, monkeypatch: pytest.MonkeyPatch, pauses: bool
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    await _saved_call(platform, "sync_task")
    platform.stores.script(step(ask_call("n1")) if pauses else answer("blue"))

    await _started_at_a_door(platform, "saved_sync_task", _writes("door_state", "door"))
    if pauses:
        assert states.written == []
        [question] = await platform.questions()
        platform.stores.script(answer("blue"))
        await platform.answer(question, "blue")

    assert states.written == [("preset_state", "own", "blue"), ("door_state", "door", "blue")]


@pytest.mark.parametrize("pauses", [False, True], ids=["unpaused", "paused"])
async def test_each_writes_its_own_end_where_a_model_waits_for_the_call_in_the_background(
    platform: AskingPlatform, states: _States, monkeypatch: pytest.MonkeyPatch, pauses: bool
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    await _saved_call(platform, "sync_task")
    await platform.saved_call("outer", tools=["saved_sync_task"], checkpoint_provider=DURABLE, thread="outer")
    calls = step(tool_call("saved_sync_task", input={"text": "which colour?"}))
    if pauses:
        platform.stores.script(calls)
        platform.stores.script(step(ask_call("n1")))
    else:
        platform.stores.script(calls, answer("done"))
        platform.stores.script(answer("blue"))

    await _started_at_a_door(platform, "outer", _writes("door_state", "door"))
    if pauses:
        assert states.written == []
        [question] = await platform.questions()
        platform.stores.script(answer("blue"))
        platform.stores.script(answer("done"))
        await platform.answer(question, "blue")

    assert states.written == [("preset_state", "own", "blue"), ("door_state", "door", "done")]


async def test_an_end_delivered_again_writes_neither_binding_again(
    platform: AskingPlatform, states: _States, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_task_branches(monkeypatch, ALICE)
    await _saved_call(platform, "sync_task")
    platform.stores.script(step(ask_call("n1")))
    await _started_at_a_door(platform, "saved_sync_task", _writes("door_state", "door"))
    [question] = await platform.questions()
    asked = await platform.store.get_state(platform.redis, question)
    assert asked is not None

    for _delivery in range(2):
        await apply_deferred_binding(asked.request.deferred_binding, "blue")

    assert states.written == [("preset_state", "own", "blue"), ("door_state", "door", "blue")]
