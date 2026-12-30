"""Each part of a binding runs as its owner, whoever runs it: a door's as the owner it carries, a preset's as its own.

Over the real use check of stored files: ``alice`` owns the preset ``greet`` and the files the bindings name, and
``bob`` runs it. A name an expression gives stays the caller's.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import TypeAdapter
from tai42_contract.app import tai42_app
from tai42_contract.presets import PresetNotFoundError, PresetOwnership
from tai42_contract.states import (
    SettledAttach,
    StateAttach,
    StateBinding,
    StateContext,
    StateInjection,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.template import TemplatedText
from tai42_kit.presets import PresetGoneError

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.presets.store import PresetStoreView
from tai42_skeleton.tools.state_binding import (
    HeldText,
    RunAttach,
    apply_binding_injections,
    apply_binding_updates,
    merge_bindings,
    run_attaches,
)

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.mcp_surface import clean_server
from .._fakes.states_facet_writes import RecordingStatesFacet
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from ._fake_states_facet import FakeStates

_TEXTS = {
    "a/who.jq": '{target_kind: "tool", target_name: "t", kind: "thread", key: .who}',
    "a/when.jq": ".who != null",
    "a/note.jq": ".note",
    "a/save.jq": '[{op: "set", path: ["last"], value: .ok}]',
    "a/once.jq": '"once"',
}


def _by_id(resource_id: str) -> TemplatedText:
    return TemplatedText(id=resource_id)


def _binding(**attach: Any) -> StateBinding:
    parts: dict[str, Any] = {
        "subject_expr": _by_id("a/who.jq"),
        "scope_expr": _by_id("a/when.jq"),
        "input_injections": [StateInjection(jq=_by_id("a/note.jq"), into="note")],
        "updates": [StateUpdate(jq=_by_id("a/save.jq"), op_id=_by_id("a/once.jq"))],
    }
    return StateBinding(states=[StateAttach(state="status", **{**parts, **attach})])


class _Presets:
    """The preset store's ownership read: ``greet`` is ``owner``'s, or gone."""

    def __init__(self) -> None:
        self.owner: str | None = "alice"

    async def preset_ownership(self, name: str) -> PresetOwnership:
        if self.owner is None:
            raise PresetNotFoundError(name)
        return PresetOwnership(owner=self.owner)


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    records = stage_gated_stored_files(monkeypatch)
    for resource_id, text in _TEXTS.items():
        stage_stored_file(records, resource_id, text, owner="alice")
    return records


@pytest.fixture
def presets() -> _Presets:
    return _Presets()


@pytest.fixture
def states() -> FakeStates:
    return FakeStates(record={"note": "stored"})


@pytest.fixture
def app(files: MemoryStoredFileOwnership, presets: _Presets, states: FakeStates) -> Iterator[Any]:
    served = SimpleNamespace(states=states, storage=instance.app.storage, presets=SimpleNamespace(store=presets))
    with tai42_app.bound(served):
        yield served


async def _settled(app: Any, attaches: list[RunAttach], run_input: dict[str, Any]) -> list[SettledAttach]:
    """What ``bob``'s run settles, as it is stored with a run that waits."""
    with bound_caller_identity("bob"):
        settled = await apply_binding_injections(app, attaches, run_input)
    stored = TypeAdapter(list[SettledAttach])
    return stored.validate_json(stored.dump_json(settled))


async def _ends(app: Any, settled: list[SettledAttach], run_input: dict[str, Any]) -> None:
    with bound_caller_identity("bob"):
        await apply_binding_updates(app, settled, run_input, {"ok": 1}, "greet", idempotency_scope="rd-1")


async def test_every_text_of_a_preset_s_binding_is_read_as_the_preset_s_owner(app: Any, states: FakeStates) -> None:
    run_input: dict[str, Any] = {"who": "k-1"}

    await _ends(app, await _settled(app, run_attaches(_binding(), preset="greet"), run_input), run_input)

    assert run_input == {"who": "k-1", "note": "stored"}
    assert [(subject.key, ops[0]["value"], op_id) for _s, subject, ops, op_id, _o in states.apply_calls] == [
        ("k-1", 1, "once")
    ]


async def test_a_named_program_s_params_and_adapter_are_read_as_the_preset_s_owner(
    app: Any, states: FakeStates, files: MemoryStoredFileOwnership
) -> None:
    stage_stored_file(files, "a/params.jq", "{who: .who}", owner="alice")
    stage_stored_file(files, "a/adapt.jq", "{v: .ok}", owner="alice")
    binding = _binding(
        input_injections=[StateInjection(template_jq="rows", params=_by_id("a/params.jq"), into="rows")],
        updates=[StateUpdate(template_jq="put", adapter=_by_id("a/adapt.jq"))],
    )
    run_input: dict[str, Any] = {"who": "k-1"}

    await _ends(app, await _settled(app, run_attaches(binding, preset="greet"), run_input), run_input)

    assert [args for _state, _subject, _name, args in states.eval_calls] == [{"who": "k-1"}]
    assert [value for _state, _subject, _name, value, _op_id, _origin in states.apply_tjq_calls] == [{"v": 1}]


@pytest.mark.parametrize(
    "door",
    [
        {"subject_expr": _by_id("a/who.jq")},
        {"scope_expr": _by_id("a/when.jq")},
        {"input_injections": [StateInjection(jq=_by_id("a/note.jq"), into="note")]},
        {"updates": [StateUpdate(jq=_by_id("a/save.jq"))]},
    ],
    ids=["subject", "scope", "injection", "update"],
)
async def test_a_door_s_text_is_read_as_the_owner_it_carries(
    app: Any, states: FakeStates, door: dict[str, Any]
) -> None:
    def attaches(owner: str) -> list[RunAttach]:
        return merge_bindings(
            run_attaches(StateBinding(states=[StateAttach(state="status", **door)]), owner=owner),
            run_attaches(_binding(), preset="greet"),
        )

    with pytest.raises(ValueValidationError, match=r"Template 'a/\w+.jq' not found"):
        await _ends(app, await _settled(app, attaches("carol"), {"who": "k-1"}), {"who": "k-1"})
    assert states.apply_calls == []

    settled = await _settled(app, attaches("alice"), {"who": "k-1"})
    # A run's end delivered with no account bound.
    await apply_binding_updates(app, settled, {"who": "k-1"}, {"ok": 1}, "greet", idempotency_scope="rd-1")
    assert {subject.key for _state, subject, *_ in states.apply_calls} == {"k-1"}


async def test_a_file_an_inline_text_of_a_binding_includes_is_read_as_the_part_s_owner(app: Any) -> None:
    binding = _binding(scope_expr=TemplatedText(content="{% include 'a/when.jq' %}"))

    assert len(await _settled(app, run_attaches(binding, preset="greet"), {"who": "k-1"})) == 1
    assert len(await _settled(app, run_attaches(binding, owner="alice"), {"who": "k-1"})) == 1
    with pytest.raises(ValueValidationError, match=r"its include 'a/when.jq' is not stored"):
        await _settled(app, run_attaches(binding, owner="bob"), {"who": "k-1"})


async def test_a_name_an_expression_of_the_preset_s_binding_gives_is_the_caller_s(
    app: Any, files: MemoryStoredFileOwnership
) -> None:
    def computed(resource_id: str) -> list[RunAttach]:
        text = TemplatedText(content="{% include name %}", kwargs={"name": resource_id})
        return run_attaches(_binding(scope_expr=text), preset="greet")

    stage_stored_file(files, "b/when.jq", "true", owner="bob")

    assert len(await _settled(app, computed("b/when.jq"), {"who": "k-1"})) == 1
    with pytest.raises(ValueValidationError, match=r"its include 'a/when.jq' is not stored"):
        await _settled(app, computed("a/when.jq"), {"who": "k-1"})


async def test_a_file_the_preset_s_owner_may_not_use_is_refused_though_the_caller_may(
    app: Any, files: MemoryStoredFileOwnership
) -> None:
    stage_stored_file(files, "b/when.jq", "true", owner="bob")

    with pytest.raises(ValueValidationError, match=r"Template 'b/when.jq' not found"):
        await _settled(app, run_attaches(_binding(scope_expr=_by_id("b/when.jq")), preset="greet"), {"who": "k-1"})


async def test_the_preset_s_owner_is_read_when_the_updates_are_made(
    app: Any, presets: _Presets, states: FakeStates
) -> None:
    run_input: dict[str, Any] = {"who": "k-1"}
    settled = await _settled(app, run_attaches(_binding(), preset="greet"), run_input)

    presets.owner = "carol"
    with pytest.raises(ValueValidationError, match=r"Template 'a/\w+.jq' not found"):
        await _ends(app, settled, run_input)

    presets.owner = "alice"
    await _ends(app, settled, run_input)
    assert len(states.apply_calls) == 1


@pytest.mark.parametrize(
    "scope", [_by_id("a/gone.jq"), TemplatedText(content="{% include 'a/gone.jq' %}")], ids=["by id", "included"]
)
async def test_a_deleted_file_the_preset_s_binding_names_says_so(app: Any, scope: TemplatedText) -> None:
    with pytest.raises(ValueValidationError, match=r"file a/gone.jq does not exist \(deleted\)"):
        await _settled(app, run_attaches(_binding(scope_expr=scope), preset="greet"), {"who": "k-1"})


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(StateUpdate(jq=_by_id("a/save.jq")), id="a stored text"),
        pytest.param(StateUpdate(jq=TemplatedText(content=_TEXTS["a/save.jq"])), id="an inline text"),
        pytest.param(StateUpdate(template_jq="put"), id="no text"),
    ],
)
async def test_the_parts_of_a_deleted_preset_are_refused_as_a_held_name_that_is_gone(
    app: Any, presets: _Presets, states: FakeStates, update: StateUpdate
) -> None:
    attaches = run_attaches(_binding(updates=[update]), preset="greet")
    settled = await _settled(app, attaches, {"who": "k-1"})

    presets.owner = None
    with pytest.raises(PresetGoneError, match=r"^preset greet does not exist \(deleted\)$"):
        await _ends(app, settled, {"who": "k-1"})
    with pytest.raises(PresetGoneError, match=r"^preset greet does not exist \(deleted\)$"):
        await _settled(app, attaches, {"who": "k-1"})
    assert states.enqueue_batch_calls == []


def _whose(into: str) -> StateBinding:
    """A binding whose injection and update write the name the library of the view they compose in gives."""
    return _binding(
        subject_expr=TemplatedText(content=_TEXTS["a/who.jq"]),
        scope_expr=None,
        input_injections=[StateInjection(jq=TemplatedText(content="whose"), into=into)],
        updates=[StateUpdate(jq=TemplatedText(content=f'[{{op: "set", path: ["{into}"], value: whose}}]'))],
    )


# The door's own subject, for an attach that names none.
_THREAD = StateContext(
    door="hook",
    candidates=SubjectCandidates(target_kind="tool", target_name="t", by_kind={"thread": "k-1"}),
    thread=None,
)

_WHOSE = TemplatedText(content="whose")
_WHOSE_ARGS = TemplatedText(content="{who: whose}")


@pytest.mark.parametrize(
    "slot",
    [
        pytest.param({"scope_expr": TemplatedText(content='whose == "dora"')}, id="scope_expr"),
        pytest.param(
            {
                "subject_expr": TemplatedText(
                    content='{target_kind: "tool", target_name: "t", kind: "thread", key: whose}'
                )
            },
            id="subject_expr",
        ),
        pytest.param(
            {"input_injections": [StateInjection(template_jq="rows", params=_WHOSE_ARGS, into="rows")]},
            id="injection params",
        ),
        pytest.param({"input_injections": [StateInjection(jq=_WHOSE, into="note")]}, id="injection jq"),
        pytest.param({"updates": [StateUpdate(template_jq="put", op_id=_WHOSE)]}, id="update op_id"),
        pytest.param({"updates": [StateUpdate(template_jq="put", adapter=_WHOSE_ARGS)]}, id="update adapter"),
        pytest.param(
            {"updates": [StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: whose}]'))]},
            id="update jq",
        ),
    ],
)
async def test_each_jq_slot_of_a_part_runs_in_the_view_of_the_part_s_owner(app: Any, slot: dict[str, Any]) -> None:
    """The slot's program, the binding's only one, calls a def the library of ``dora``'s view alone holds."""
    asked = serve_owner_views(dora='def whose: "dora";')
    app.states = FakeStates(record={}, ctx=_THREAD)
    run_input: dict[str, Any] = {"who": "k-1"}
    binding = StateBinding(states=[StateAttach(state="status", **slot)])

    await _ends(app, await _settled(app, run_attaches(binding, owner="dora"), run_input), run_input)

    assert asked == ["dora"]


async def test_a_door_s_part_keeps_the_owner_it_started_under_and_a_preset_s_follows_its_record(
    app: Any, presets: _Presets, states: FakeStates
) -> None:
    serve_owner_views(**{name: f'def whose: "{name}";' for name in ("alice", "carol", "dora")})
    run_input: dict[str, Any] = {"who": "k-1"}
    merged = merge_bindings(run_attaches(_whose("door"), owner="dora"), run_attaches(_whose("preset"), preset="greet"))
    assert len(merged) == 1

    settled = await _settled(app, merged, run_input)
    assert (run_input["door"], run_input["preset"]) == ("dora", "alice")

    presets.owner = "carol"
    await apply_binding_updates(app, settled, run_input, {"ok": 1}, "greet", idempotency_scope="rd-1")
    written = {op["path"][0]: op["value"] for _state, _subject, ops, *_ in states.apply_calls for op in ops}
    assert written == {"door": "dora", "preset": "carol"}


def _reading_and_writing(name: str) -> StateBinding:
    """A binding with a named and a custom part on each side of the run, each placing its value under ``name``."""
    return _binding(
        scope_expr=None,
        input_injections=[
            StateInjection(template_jq="rows", into=f"{name}_rows"),
            StateInjection(jq=TemplatedText(content=".note"), into=name),
        ],
        updates=[StateUpdate(template_jq="put"), StateUpdate(jq=TemplatedText(content="[]"))],
    )


async def test_the_state_of_a_merged_attach_is_asked_of_each_part_s_owner(app: Any, states: FakeStates) -> None:
    merged = merge_bindings(
        run_attaches(_reading_and_writing("door"), owner="dora"),
        run_attaches(_reading_and_writing("preset"), preset="greet"),
    )
    # The door's own subject text, which its owner may read.
    merged = [replace(merged[0], subject_expr=HeldText(TemplatedText(content=_TEXTS["a/who.jq"]), owner="dora"))]

    settled = await _settled(app, merged, {"who": "k-1"})
    assert states.asked == [
        ("resolve_subject", "status", "dora"),
        ("eval_template_jq_batch", "status", "dora"),
        ("eval_template_jq_batch", "status", "alice"),
        ("read", "status", "dora"),
        ("read", "status", "alice"),
    ]

    states.asked.clear()
    # A run's end delivered with no account bound.
    await apply_binding_updates(app, settled, {"who": "k-1"}, {"ok": 1}, "greet", idempotency_scope="rd-1")
    assert states.asked == [
        ("read", "status", "dora"),
        ("read", "status", "alice"),
        ("write", "status", "dora"),
        ("write", "status", "dora"),
        ("write", "status", "alice"),
        ("write", "status", "alice"),
    ]


async def test_a_subject_no_expression_gives_is_asked_of_the_owner_of_the_binding_naming_the_state(app: Any) -> None:
    app.states = FakeStates(record={}, ctx=_THREAD)
    bare = StateBinding(states=[StateAttach(state="status")])

    await _settled(app, run_attaches(bare, preset="greet"), {})
    await _settled(app, merge_bindings(run_attaches(bare, owner="dora"), run_attaches(bare, preset="greet")), {})

    assert [principal for _call, _state, principal in app.states.asked] == ["alice", "dora"]


async def test_a_binding_no_record_holds_is_the_caller_s(app: Any) -> None:
    with bound_caller_identity("bob"):
        [attach] = run_attaches(_binding())

    parts = [attach.subject_expr, attach.scope_expr, *attach.input_injections, *attach.updates]
    assert [(part.preset, part.owner) for part in parts if part is not None] == [(None, "bob")] * 4


@pytest.mark.usefixtures("preset_use_admitted", "door_context", clean_server.__name__)
async def test_a_dispatched_preset_s_own_binding_is_read_as_its_owner(
    presets: _Presets, monkeypatch: pytest.MonkeyPatch
) -> None:
    facet = RecordingStatesFacet(record={"note": "stored"})
    seen: list[str | None] = []

    async def _admitted(*_args: Any) -> None:
        """The caller may dispatch the tool: whose right its binding is read with is what the test proves."""

    async with instance.app.app_context(Manifest.model_validate({})):
        records = stage_gated_stored_files(monkeypatch)
        for resource_id, text in _TEXTS.items():
            stage_stored_file(records, resource_id, text, owner="alice")
        facet.patch_onto(instance.app._states_facet, monkeypatch)
        monkeypatch.setattr(instance.app._tool_binding, "_authorize_execution_dispatch", _admitted)
        monkeypatch.setattr(PresetStoreView, "preset_ownership", lambda _store, name: presets.preset_ownership(name))

        @instance.app.tools.tool(force=True)
        async def base(who: str, note: str | None = None) -> dict[str, Any]:
            """Answer, keeping the injected note."""
            seen.append(note)
            return {"ok": who}

        await instance.app.preset_manager.register("greet", "base", {}, [], "d", state_binding=_binding(), version=1)
        with bound_caller_identity("bob"):
            assert await instance.app.tools.run_tool("greet", {"who": "k-1"}) == {"ok": "k-1"}

    assert seen == ["stored"]
    assert facet.applies == [("__custom__", [{"op": "set", "path": ["last"], "value": "k-1"}])]
