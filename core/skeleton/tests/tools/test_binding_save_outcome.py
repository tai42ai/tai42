"""A door binding's ``on: "outcome"`` update's program is judged at save by the rule its run applies.

The run takes the reply's delivery status on the program's input as ``status``; a program that rule
would refuse on every run is refused at save. Whether the run has a reply is judged when it applies.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.states import StateAttach, StateBinding, StateTemplateDocument, StateUpdate
from tai42_contract.states.errors import ValueValidationError
from tai42_contract.template import TemplatedText

from tai42_skeleton.tools.binding_save import saved_binding, validate_binding
from tai42_skeleton.tools.programs_attach_guard import (
    BindingHolder,
    conversation_config_holder,
    hook_holder,
    preset_holder,
    schedule_holder,
)

from ._fake_states_facet import FakeStates, fake_app


def _states(params: list[str]) -> FakeStates:
    """A state ``marks`` holding template ``log`` whose update program ``mark`` declares ``params``."""
    template = StateTemplateDocument.model_validate(
        {
            "name": "log",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "params": params, "writes": [], "jq": {"content": "[]"}}},
        }
    )
    return FakeStates(attached={"marks": ["log"]}, templates={"log": template})


def _binding(*, adapter: str | None) -> StateBinding:
    """A binding whose one update applies program ``mark`` on the reply's outcome."""
    update = StateUpdate(
        template_jq="mark", adapter=None if adapter is None else TemplatedText(content=adapter), on="outcome"
    )
    return StateBinding(
        states=[StateAttach(state="marks", subject_expr=TemplatedText(content=".id"), updates=[update])]
    )


async def _save(app: Any, binding: StateBinding, holder: BindingHolder | None) -> None:
    async with saved_binding(app, binding, holder=holder):
        pass


async def test_an_outcome_update_whose_program_does_not_declare_status_is_refused() -> None:
    with pytest.raises(ValueValidationError, match=r"'mark' on state 'marks'.*\['label'\].*not 'status'"):
        await validate_binding(
            fake_app(_states(["label"])), _binding(adapter="{label: .label}"), holder=preset_holder("p1")
        )


async def test_a_status_only_outcome_update_with_no_adapter_is_refused_as_its_input_is_the_run_input() -> None:
    with pytest.raises(ValueValidationError, match=r"'mark' on state 'marks'.*no adapter.*input carries \[\]"):
        await validate_binding(fake_app(_states(["status"])), _binding(adapter=None), holder=preset_holder("p1"))


@pytest.mark.parametrize(
    ("params", "adapter"),
    [(["status", "label"], "{label: .label}"), (["status"], "{}"), ([], None)],
    ids=["status and a param", "status only", "no params"],
)
@pytest.mark.parametrize(
    "holder",
    [preset_holder("p1"), conversation_config_holder("agent", "a1"), hook_holder("h1"), schedule_holder("s1"), None],
    ids=["preset", "conversation config", "hook", "schedule", "run-once fire"],
)
async def test_an_outcome_update_whose_program_the_run_can_fill_is_accepted_under_every_holder(
    params: list[str], adapter: str | None, holder: BindingHolder | None
) -> None:
    await _save(fake_app(_states(params)), _binding(adapter=adapter), holder)
