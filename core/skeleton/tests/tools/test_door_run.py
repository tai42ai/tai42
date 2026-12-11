"""The outermost-run helper every door enters: it arms the binding guard and opens the run's stage scope.

A door that enters :func:`door_run` with no binding still makes its run the outermost one, so a
preset dispatched under it is nested and applies none of its own binding. A door's result check
judges every clean terminal, with or without a binding, before the binding's updates apply; a
refusal is the run's failed terminal and applies none.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.interactions import RunTerminalFailed
from tai42_contract.states import StateBinding, StateUpdate
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ResultRefused, result_refused_outcome

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import stage_frames
from tai42_skeleton.tools.door_run import _binding_scope_armed, door_run

from .test_dispatch_scope_binding import (  # noqa: F401 (autouse fixture)
    _attach,
    _clean_server,
    _FakeStates,
    _register_preset,
)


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
    fake = _FakeStates(record={})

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


class _Check:
    """A door's result check that records what it judged and refuses ``refused``."""

    def __init__(self, refused: object = None) -> None:
        self.refused = refused
        self.seen: list[object] = []

    async def __call__(self, result: object, /) -> None:
        self.seen.append(result)
        if result == self.refused:
            raise ResultRefused("no")


def _set_ok_binding() -> StateBinding:
    return StateBinding(
        states=[_attach(updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["v"], value: .ok}]'))])]
    )


@pytest.mark.parametrize("check", [_Check(), None], ids=["passing", "none"])
def test_door_run_applies_its_updates_after_a_check_that_passes(monkeypatch: pytest.MonkeyPatch, check) -> None:
    fake = _FakeStates(record={})

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            async with door_run(app, _set_ok_binding(), {}, "door", check) as observed:
                observed.observe({"ok": 1})
            assert fake.applies == [("__custom__", [{"op": "set", "path": ["v"], "value": 1}])]

    asyncio.run(run())
    if check is not None:
        assert check.seen == [{"ok": 1}]


def test_door_run_checks_before_it_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeStates(record={})
    check = _Check(refused={"ok": 1})

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            with pytest.raises(RunTerminalFailed) as raised:
                async with door_run(app, _set_ok_binding(), {}, "door", check) as observed:
                    observed.observe({"ok": 1})
            assert raised.value.outcome == result_refused_outcome("no")
            assert isinstance(raised.value.__cause__, ResultRefused)
            assert fake.applies == []

    asyncio.run(run())


def test_door_run_never_checks_a_park(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_contract.interactions import SuspendedInteraction

    fake = _FakeStates(record={})
    check = _Check()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            async with door_run(app, _set_ok_binding(), {}, "door", check) as observed:
                observed.observe(SuspendedInteraction(interaction_id="i1"))
            assert fake.applies == []

    asyncio.run(run())
    assert check.seen == []


def test_door_run_with_no_binding_still_judges_the_terminal() -> None:
    check = _Check(refused={"ok": 1})

    async def run() -> None:
        with pytest.raises(RunTerminalFailed) as raised:
            async with door_run(app, None, {}, "door", check) as observed:
                observed.observe({"ok": 1})
        assert raised.value.outcome == result_refused_outcome("no")

    asyncio.run(run())
    assert check.seen == [{"ok": 1}]
