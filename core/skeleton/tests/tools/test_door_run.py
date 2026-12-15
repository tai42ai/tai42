"""The outermost-run helper every door enters: it arms the binding guard and opens the run's stage scope.

A door that enters :func:`door_run` with no binding still makes its run the outermost one, so a
preset dispatched under it is nested and applies none of its own binding.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.states import StateBinding, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import stage_frames
from tai42_skeleton.tools.door_run import _binding_scope_armed, door_run

from .._fakes.mcp_surface import clean_server
from .._fakes.states_facet_writes import RecordingStatesFacet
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
