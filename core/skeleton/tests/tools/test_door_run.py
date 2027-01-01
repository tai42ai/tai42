"""The outermost-run helper every door enters: it arms the binding guard and opens the run's stage scope.

A door that enters :func:`door_run` with no binding still makes its run the outermost one, so a
preset dispatched under it is nested and applies none of its own binding. The arguments a door owns
are written over the run input after its binding's injections, and no run started inside takes them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest
from tai42_contract.interactions import (
    DeferredBinding,
    ResumeBuffered,
    ResumeHandedOff,
    SuspendedInteraction,
    current_deferred_binding,
    deferred_binding_scope,
    take_deferred_binding,
)
from tai42_contract.states import StateAttach, StateBinding, StateInjection, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.tools import stage_frames
from tai42_skeleton.tools.door_run import DoorRun, _binding_scope_armed, _door_arguments, door_arguments, door_run
from tai42_skeleton.tools.stage_frames import StageFrame
from tai42_skeleton.tools.state_binding import run_attaches

from .._fakes.mcp_surface import clean_server
from .._fakes.settled_attaches import THREAD_SUBJECT, settled
from .._fakes.states_facet_writes import RecordingStatesFacet
from ._fake_states_facet import FakeStates, fake_app
from .test_dispatch_scope_binding import _attach, _register_preset

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


def test_door_run_with_no_binding_arms_the_guard_and_opens_the_stage_scope() -> None:
    async def run() -> None:
        outer_frame = Mock(spec=StageFrame)
        outer_frames_token = stage_frames._STAGE_FRAMES.set((outer_frame,))
        try:
            assert _binding_scope_armed.get() is False
            async with door_run(app, [], {}, "door", run_delivery_id=None) as observed:
                assert _binding_scope_armed.get() is True
                assert stage_frames._STAGE_FRAMES.get() == ()
                observed.observe({"ok": 1})
                assert observed.succeeded is True
            assert _binding_scope_armed.get() is False
            assert stage_frames._STAGE_FRAMES.get() == (outer_frame,)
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
            async with door_run(app, [], {}, "door", run_delivery_id=None):
                await app.tools.run_tool("bound", {"x": 1})
            assert fake.applies == []

    asyncio.run(run())


def _custom_last() -> StateBinding:
    return StateBinding(
        states=[_attach(updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))])]
    )


def test_the_binding_names_the_run_the_door_started(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            RecordingStatesFacet().patch_onto(app._states_facet, monkeypatch)
            async with door_run(
                app, run_attaches(_custom_last(), owner="alice"), {"x": 1}, "door", run_delivery_id="rd-1"
            ) as observed:
                observed.observe_park()
                assert current_deferred_binding() == DeferredBinding(
                    attaches=settled(_custom_last(), THREAD_SUBJECT.model_copy(update={"key": "1"})),
                    run_input={"x": 1},
                    door_id="door",
                    run_delivery_id="rd-1",
                )

    asyncio.run(run())


def test_a_door_that_starts_no_run_leaves_the_binding_in_force_as_it_is() -> None:
    of_the_run = DeferredBinding(
        attaches=settled(_custom_last()), run_input={}, door_id="another", run_delivery_id="rd-1"
    )

    async def run() -> None:
        with deferred_binding_scope(of_the_run):
            async with door_run(
                fake_app(FakeStates(record={})),
                run_attaches(_injecting_thread(), owner="alice"),
                {},
                "door",
                run_delivery_id=None,
            ) as observed:
                observed.observe_park()
                assert current_deferred_binding() is of_the_run

    asyncio.run(run())


def test_a_clean_terminal_applies_the_binding_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = RecordingStatesFacet()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            async with door_run(
                app, run_attaches(_custom_last(), owner="alice"), {}, "door", run_delivery_id=None
            ) as observed:
                observed.observe({"ok": 7})
            assert fake.applies == [("__custom__", [{"op": "set", "path": ["last"], "value": 7}])]

    asyncio.run(run())


def test_a_parked_terminal_applies_no_binding_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = RecordingStatesFacet()

    async def run() -> None:
        async with app.app_context(Manifest.model_validate({})):
            fake.patch_onto(app._states_facet, monkeypatch)
            async with door_run(
                app, run_attaches(_custom_last(), owner="alice"), {}, "door", run_delivery_id=None
            ) as observed:
                observed.observe(SuspendedInteraction(interaction_id="i-1"))
            assert fake.applies == []

    asyncio.run(run())


class _ClosingStates(FakeStates):
    """A states facet that names each step of a run's end in order."""

    def __init__(self) -> None:
        super().__init__(record={})
        self.steps: list[str] = []

    async def record_write_set(self, set_key: str) -> None:
        self.steps.append("close")
        await super().record_write_set(set_key)

    async def enqueue_batch(self, writes: Any, *, on_outcome: Any = ()) -> Any:
        self.steps.append("write")
        return await super().enqueue_batch(writes, on_outcome=on_outcome)


def _steps_of_an_end(
    binding: StateBinding, end: Callable[[DoorRun], None], *, run_delivery_id: str | None = "rd-1", asks: bool = True
) -> list[str]:
    """What the door does in its states where its run ends by ``end``, after it asked a question with ``asks``."""
    states = _ClosingStates()

    async def run() -> None:
        async with door_run(
            fake_app(states), run_attaches(binding, owner="alice"), {}, "door", run_delivery_id=run_delivery_id
        ) as observed:
            if asks:
                take_deferred_binding()
            end(observed)

    asyncio.run(run())
    return states.steps


def _ends_well(observed: DoorRun) -> None:
    observed.observe({"ok": 7})


def test_a_run_that_asked_closes_its_update_set_before_it_writes() -> None:
    assert _steps_of_an_end(_custom_last(), _ends_well) == ["close", "write"]


def test_a_run_that_asked_and_answered_a_failed_call_closes_its_update_set_and_writes_nothing() -> None:
    assert _steps_of_an_end(_custom_last(), DoorRun.observe_failure) == ["close"]


def test_a_run_that_answered_a_failed_call_writes_nothing() -> None:
    assert _steps_of_an_end(_custom_last(), DoorRun.observe_failure, asks=False) == []


@pytest.mark.parametrize(
    "pauses",
    [
        lambda observed: observed.observe(SuspendedInteraction(interaction_id="i-1")),
        lambda observed: observed.observe(ResumeBuffered(remaining_ids=["i-1"])),
        lambda observed: observed.observe(ResumeHandedOff()),
        lambda observed: observed.observe_park(),
    ],
    ids=["suspended", "buffered", "handed off", "recognized park"],
)
def test_a_run_that_paused_keeps_its_update_set_open(pauses: Callable[[DoorRun], None]) -> None:
    assert _steps_of_an_end(_custom_last(), pauses) == []


def test_a_run_that_asked_nothing_closes_nothing() -> None:
    assert _steps_of_an_end(_custom_last(), _ends_well, asks=False) == ["write"]


def test_a_door_that_starts_no_run_closes_nothing() -> None:
    assert _steps_of_an_end(_custom_last(), _ends_well, run_delivery_id=None) == ["write"]


def test_a_binding_with_no_update_closes_nothing() -> None:
    assert "close" not in _steps_of_an_end(_injecting_thread(), _ends_well)


def test_a_binding_taken_inside_a_task_of_the_run_is_seen_at_its_end() -> None:
    states = _ClosingStates()

    async def asks() -> None:
        assert take_deferred_binding() is not None

    async def run() -> None:
        async with door_run(
            fake_app(states), run_attaches(_custom_last(), owner="alice"), {}, "door", run_delivery_id="rd-1"
        ) as observed:
            await asyncio.gather(asks())
            _ends_well(observed)

    asyncio.run(run())

    assert states.steps == ["close", "write"]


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
            async with door_run(
                fake_app(FakeStates(record={})),
                run_attaches(binding, owner="alice"),
                run_input,
                "door",
                run_delivery_id=None,
            ):
                inside = _door_arguments.get()
        return run_input, inside

    run_input, inside = asyncio.run(run())

    assert run_input == {"x": 1, "thread": "the door's"}
    assert inside is None


_KEYED_BY_WHO = '{target_kind: "tool", target_name: "t", kind: "thread", key: .who}'
_SAVES_RESULT = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .ok}]'))


def _injects(into: str, value: str, **attach: Any) -> StateAttach:
    return StateAttach(
        state="status",
        subject_expr=TemplatedText(content=_KEYED_BY_WHO),
        input_injections=[StateInjection(jq=TemplatedText(content=value), into=into)],
        updates=[_SAVES_RESULT],
        **attach,
    )


def _written_keys(*attaches: StateAttach) -> list[str]:
    """The key of each record the attaches' updates write, in a run whose input names ``k-1``."""
    states = FakeStates(record={"note": "stored"})

    async def run() -> None:
        async with door_run(
            fake_app(states),
            run_attaches(StateBinding(states=list(attaches)), owner="alice"),
            {"who": "k-1"},
            "door",
            run_delivery_id="rd-1",
        ) as observed:
            _ends_well(observed)

    asyncio.run(run())
    return [subject.key for _state, subject, _ops, _op_id, _origin in states.apply_calls]


def test_an_update_goes_to_the_record_its_injection_read_though_the_injection_changed_the_key_s_field() -> None:
    assert _written_keys(_injects("who", '"k-2"')) == ["k-1"]


def test_an_update_is_made_though_its_injection_changed_what_the_condition_reads() -> None:
    assert _written_keys(_injects("note", ".note", scope_expr=TemplatedText(content=".note == null"))) == ["k-1"]


def test_every_attach_is_settled_over_the_input_before_any_attach_injects() -> None:
    reads_note = _injects("other", ".note", scope_expr=TemplatedText(content=".note == null"))

    assert _written_keys(_injects("note", ".note"), _injects("who", '"k-2"'), reads_note) == ["k-1"] * 3


def test_an_attach_its_condition_skipped_stays_skipped_though_an_injection_changed_what_it_reads() -> None:
    skipped = _injects("other", ".note", scope_expr=TemplatedText(content=".note != null"))

    assert _written_keys(_injects("note", ".note"), skipped) == ["k-1"]
