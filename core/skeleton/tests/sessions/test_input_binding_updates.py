"""The updates of an input's state binding at its turn's end: an ``on: outcome`` one waits for a reply only where the
turn answers one, and is dropped unapplied where it answers none, the binding's other updates applied."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateContext,
    StateInjection,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.template import TemplatedText

from tai42_skeleton.app import instance
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding, bind_input
from tai42_skeleton.sessions.input_shaping import ShapedInput

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.settled_attaches import settled
from ..tools._fake_states_facet import FakeStates, fake_app

_FIRE = StateContext(door="hook", candidates=SubjectCandidates(target_kind="agent", target_name="helper"), thread=None)


def _bound() -> BoundInput:
    """An input whose binding holds one update on the turn's value and one held for the reply's outcome."""
    binding = StateBinding(
        states=[
            StateAttach(
                state="status",
                updates=[
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .}]')),
                    StateUpdate(template_jq="mark", adapter=TemplatedText(content='{label: "heard"}'), on="outcome"),
                ],
            )
        ]
    )
    return BoundInput(InputBinding(attaches=settled(binding), state_context=_FIRE), ShapedInput(text="k-1"))


async def test_a_turn_that_answers_no_reply_drops_its_outcome_update_and_applies_the_others() -> None:
    states = FakeStates(record={}, ctx=_FIRE)

    await _bound().apply_updates(fake_app(states), "done", input_id="in-1", answers_reply=False)

    ((write,),) = states.enqueue_batch_calls
    assert write.ops == [{"op": "set", "path": ["last"], "value": "done"}]


async def test_an_input_s_update_goes_to_the_record_its_injection_read_though_that_changed_its_key() -> None:
    states = FakeStates(record={"note": "k-2"}, ctx=_FIRE)
    binding = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".text"),
                scope_expr=TemplatedText(content='.text == "k-1"'),
                input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")],
                updates=[StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .}]'))],
            )
        ]
    )

    bound = await bind_input(fake_app(states), binding, _FIRE, ShapedInput(text="k-1"), owner="alice")
    stored = InputBinding.model_validate(bound.binding.model_dump(mode="json"))
    await BoundInput(stored, bound.shaped).apply_updates(fake_app(states), "done", input_id="in-1", answers_reply=False)

    assert bound.shaped.text == "k-2"
    assert [(subject.key, ops[0]["value"]) for _state, subject, ops, _op_id, _origin in states.apply_calls] == [
        ("k-1", "done")
    ]


async def test_a_stored_input_s_update_composes_in_the_view_of_its_binding_s_owner() -> None:
    """The turn's end reads the owner off the input's row: no identity is bound there."""
    serve_owner_views(dora='def whose: "dora";')
    states = FakeStates(record={}, ctx=_FIRE)
    names_its_owner = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["whose"], value: whose}]'))
    binding = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".text"), updates=[names_its_owner])]
    )

    bound = await bind_input(fake_app(states), binding, _FIRE, ShapedInput(text="k-1"), owner="dora")
    stored = InputBinding.model_validate_json(bound.binding.model_dump_json())
    await BoundInput(stored, bound.shaped).apply_updates(fake_app(states), "done", input_id="in-1", answers_reply=False)

    ((_state, _subject, ops, _op_id, _origin),) = states.apply_calls
    assert ops == [{"op": "set", "path": ["whose"], "value": "dora"}]


async def test_a_stored_text_of_an_input_s_update_is_read_as_its_binding_s_owner_where_another_server_ends_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server that ends the turn holds the input's row alone: no account is bound there."""
    files = stage_gated_stored_files(monkeypatch)
    stage_stored_file(files, "a/save.jq", '[{op: "set", path: ["last"], value: .}]', owner="alice")
    states = FakeStates(record={}, ctx=_FIRE)
    app = SimpleNamespace(states=states, storage=instance.app.storage)
    update = StateUpdate(jq=TemplatedText(id="a/save.jq"))
    binding = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".text"), updates=[update])]
    )

    with bound_caller_identity("alice"):
        bound = await bind_input(app, binding, _FIRE, ShapedInput(text="k-1"), owner="alice")  # type: ignore[arg-type]
    stored = InputBinding.model_validate_json(bound.binding.model_dump_json())
    await BoundInput(stored, bound.shaped).apply_updates(app, "done", input_id="in-1", answers_reply=False)  # type: ignore[arg-type]

    ((write,),) = states.enqueue_batch_calls
    assert write.ops == [{"op": "set", "path": ["last"], "value": "done"}]
    assert write.principal == "alice"
