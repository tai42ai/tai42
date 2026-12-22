"""The updates of an input's state binding at its turn's end: an ``on: outcome`` one waits for a reply only where the
turn answers one, and is dropped unapplied where it answers none, the binding's other updates applied."""

from __future__ import annotations

from tai42_contract.states import StateAttach, StateBinding, StateContext, StateUpdate, SubjectCandidates
from tai42_contract.template import TemplatedText

from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput

from ..tools._fake_states_facet import FakeStates, fake_app

_FIRE = StateContext(door="hook", candidates=SubjectCandidates(target_kind="agent", target_name="helper"), thread=None)


def _bound() -> BoundInput:
    """An input whose binding holds one update on the turn's value and one held for the reply's outcome."""
    binding = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".text"),
                updates=[
                    StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: .}]')),
                    StateUpdate(template_jq="mark", adapter=TemplatedText(content='{label: "heard"}'), on="outcome"),
                ],
            )
        ]
    )
    return BoundInput(InputBinding(state_binding=binding, state_context=_FIRE), ShapedInput(text="k-1"))


async def test_a_turn_that_answers_no_reply_drops_its_outcome_update_and_applies_the_others() -> None:
    states = FakeStates(record={}, ctx=_FIRE)

    await _bound().apply_updates(fake_app(states), "done", input_id="in-1", answers_reply=False)

    ((write,),) = states.enqueue_batch_calls
    assert write.ops == [{"op": "set", "path": ["last"], "value": "done"}]
