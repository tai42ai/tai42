"""The outermost-run helper every door enters: it arms the binding guard and opens the run's stage scope.

A door that enters :func:`door_run` with no binding still makes its run the outermost one, so a
preset dispatched under it is nested and applies none of its own binding. The arguments a door owns
are written over the run input after its binding's injections, and no run started inside takes them.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.states import StateAttach, StateBinding, StateInjection, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import stage_frames
from tai42_skeleton.tools.door_run import _binding_scope_armed, _door_arguments, door_arguments, door_run

from .._fakes.mcp_surface import clean_server
from .._fakes.states_facet_writes import RecordingStatesFacet
from ._fake_states_facet import FakeStates, fake_app
from .test_dispatch_scope_binding import _attach, _register_preset

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


def test_door_run_with_no_binding_arms_the_guard_and_opens_the_stage_scope() -> None:
    async def run() -> None:
        outer_frames_token = stage_frames._STAGE_FRAMES.set(("outer-frame",))  # type: ignore[arg-type]
        try:
            assert _binding_scope_armed.get() is False
            async with door_run(app, None, {}, "door") as observed:
                assert _binding_scope_armed.get() is True
                assert stage_frames._STAGE_FRAMES.get() == ()
                observed.observe({"ok": 1})
                assert observed.succeeded is True
            assert _binding_scope_armed.get() is False
            assert stage_frames._STAGE_FRAMES.get() == ("outer-frame",)
        finally:
            stage_frames._STAGE_FRAMES.reset(outer_frames_token)

    asyncio.run(run())


def test_a_preset_dispatched_under_a_bindingless_door_run_applies_none_of_its_own_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}
    fake = RecordingStatesFacet()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            binding = StateBinding(
                states=[_attach(updates=[StateUpdate(template_jq="mark", adapter=TemplatedText(content="{v: .ok}"))])]
            )
            await _register_preset("bound", binding, seen)
            async with door_run(app, None, {}, "door"):
                await app.tools.run_tool("bound", {"x": 1})
            assert fake.applies == []

    asyncio.run(run())


def _custom_last() -> StateBinding:
    return StateBinding(
        states=[_attach(updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))])]
    )


def test_a_clean_terminal_applies_the_binding_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = RecordingStatesFacet()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            async with door_run(app, _custom_last(), {}, "door") as observed:
                observed.observe({"ok": 7})
            assert fake.applies == [("__custom__", [{"op": "set", "path": ["last"], "value": 7}])]

    asyncio.run(run())


def test_a_parked_terminal_applies_no_binding_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = RecordingStatesFacet()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            async with door_run(app, _custom_last(), {}, "door") as observed:
                observed.observe(SuspendedInteraction(interaction_id="i-1"))
            assert fake.applies == []

    asyncio.run(run())


def _injecting_thread() -> StateBinding:
    return StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content='{target_kind: "tool", target_name: "t", kind: "thread", key: "k"}'),
                input_injections=[StateInjection(jq=TemplatedText(content='"from the binding"'), into="thread")],
            )
        ]
    )


@pytest.mark.parametrize("binding", [None, _injecting_thread()], ids=["no binding", "a binding setting thread"])
def test_the_door_arguments_are_written_over_the_input_after_the_injections(binding: StateBinding | None) -> None:
    async def run() -> tuple[dict[str, Any], object]:
        run_input: dict[str, Any] = {"x": 1}
        with door_arguments({"thread": "the door's"}):
            async with door_run(fake_app(FakeStates(record={})), binding, run_input, "door"):
                inside = _door_arguments.get()
        return run_input, inside

    run_input, inside = asyncio.run(run())

    assert run_input == {"x": 1, "thread": "the door's"}
    assert inside is None
