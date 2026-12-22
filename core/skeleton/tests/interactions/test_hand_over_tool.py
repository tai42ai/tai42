"""The hand-over to a tool target, called by a record kind of these tests' own: the shared visit, as it is given."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from tai42_contract.interactions import ResumeItem, TakeItem, ToolHandOver, VisitAct, VisitOutcome
from tai42_contract.states import StateAttach, StateBinding

from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.interactions.hand_over import hand_over


async def _start(extras: Mapping[str, Any]) -> str:
    return "started"


async def _on_act(act: VisitAct) -> None:
    return None


async def test_a_fire_at_a_tool_goes_through_the_visit_with_what_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = VisitOutcome(action="started", kind="result", result="done")
    visits: list[dict[str, Any]] = []

    async def recorded_visit(**request: Any) -> VisitOutcome:
        visits.append(request)
        return outcome

    monkeypatch.setattr(hand_over_module, "visit", recorded_visit)
    binding = StateBinding(states=[StateAttach(state="status")])
    resume: list[ResumeItem | TakeItem] = [ResumeItem(id="i-1", payload="yes")]

    handed = await hand_over(
        ToolHandOver(
            target_name="beacon_tool",
            cancel=["i-0"],
            resume=resume,
            start=_start,
            extras={"tone": "plain"},
            state_binding=binding,
            receives_outcome=False,
            on_act=_on_act,
        )
    )

    assert handed is outcome
    assert visits == [
        {
            "target_name": "beacon_tool",
            "cancel": ["i-0"],
            "resume": resume,
            "start": _start,
            "extras": {"tone": "plain"},
            "state_binding": binding,
            "receives_outcome": False,
            "on_act": _on_act,
        }
    ]
