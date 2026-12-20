"""The caller-ask landing seam: a caller ask about to park where the declaration in force says NO landing fails.

The guarantee lives at the ask park path (``resolve_async_continuation``): it is the ONE place every
door and every nesting depth funnels through. A caller ask under an absent landing raises the typed
refusal signal (``CallerAskNoLanding``) BEFORE any state is written; a user ask, a present landing, and a
door that declared nothing are all left to the ordinary park path. A holder's declaration outranks the
door's for the judgment, and the park stores the door's alone.
"""

from __future__ import annotations

import pytest
from tai42_contract.interactions import (
    CallerAskLanding,
    CallerAskNoLanding,
    RunTerminalFailed,
    caller_ask_no_landing_outcome,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    reset_resume_continuation_tool,
    set_resume_continuation_tool,
)
from tai42_contract.tools import RunDelivery, run_delivery
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.execution import bind_execution_identity
from tai42_skeleton.interactions.ask.park import resolve_async_continuation

from .._fakes.access_control_gate import set_execution_gate
from ._continuation_support import visit_state_context

_DOOR_CANNOT_LAND = CallerAskLanding(can_land=False, label="chat")
_HOLDER_LANDS = CallerAskLanding(can_land=True, label="holder")


def test_caller_ask_under_absent_landing_fails_typed_before_any_state() -> None:
    # The seam raises the TYPED refusal signal, a run failure naming the route and the caller-ask tool
    # with the outcome's message as its text — not a RuntimeError the ordinary park path would raise
    # for a missing driver, and not a tool-level error a model could read.
    with (
        declare_caller_ask_landing(_DOOR_CANNOT_LAND),
        pytest.raises(CallerAskNoLanding) as excinfo,
    ):
        resolve_async_continuation("caller")
    assert isinstance(excinfo.value, RunTerminalFailed)
    outcome = excinfo.value.outcome
    assert outcome == caller_ask_no_landing_outcome("chat")
    assert outcome["route"] == "chat"
    assert outcome["tool"] == "ask"
    assert "reply/resume" in outcome["message"]
    assert str(excinfo.value) == outcome["message"]


def test_user_ask_under_absent_landing_is_not_refused() -> None:
    # A user ask is delivered out of band and resumed by its own answer; it needs no caller landing.
    # The landing check does not fire, so the next prerequisite (a bound resuming driver) is what
    # raises — a plain RuntimeError, never the typed run failure.
    with (
        declare_caller_ask_landing(CallerAskLanding(can_land=False, label="chat")),
        pytest.raises(RuntimeError, match="resuming driver"),
    ):
        resolve_async_continuation("user")


def test_caller_ask_with_present_landing_passes_the_landing_check() -> None:
    # Landing present: the caller-ask landing check passes and the seam proceeds to its other
    # prerequisites (the driver), which raise a plain RuntimeError — proving the ask was NOT refused
    # on landing.
    with (
        declare_caller_ask_landing(CallerAskLanding(can_land=True, label="chat")),
        pytest.raises(RuntimeError, match="resuming driver"),
    ):
        resolve_async_continuation("caller")


def test_caller_ask_with_no_declared_landing_is_not_refused() -> None:
    # A door that declared nothing makes no claim: a caller ask is not refused on landing (the driver
    # prerequisite raises instead).
    with pytest.raises(RuntimeError, match="resuming driver"):
        resolve_async_continuation("caller")


def test_a_holder_that_lands_takes_a_caller_ask_its_door_cannot_land() -> None:
    # The holder waits around the run and takes its caller's question: the landing check passes and the
    # next prerequisite (a bound resuming driver) is what raises.
    with (
        declare_caller_ask_landing(_DOOR_CANNOT_LAND),
        declare_holder_caller_ask_landing(_HOLDER_LANDS),
        pytest.raises(RuntimeError, match="resuming driver"),
    ):
        resolve_async_continuation("caller")


def test_a_holder_that_cannot_land_refuses_under_a_door_that_can() -> None:
    with (
        declare_caller_ask_landing(CallerAskLanding(can_land=True, label="chat")),
        declare_holder_caller_ask_landing(CallerAskLanding(can_land=False, label="held")),
        pytest.raises(CallerAskNoLanding) as excinfo,
    ):
        resolve_async_continuation("caller")
    assert excinfo.value.outcome["route"] == "held"


async def test_a_park_under_a_holder_stores_the_doors_declaration_alone(monkeypatch) -> None:
    # A holder stands only while it waits around the run: the park keeps the door's declaration, so a
    # resume with nobody waiting is judged by the door.
    set_execution_gate(monkeypatch, enable=False)
    token = set_resume_continuation_tool("resume_tool")
    try:
        with (
            run_delivery(RunDelivery("rd-held", None)),
            state_context(visit_state_context()),
            declare_caller_ask_landing(_DOOR_CANNOT_LAND),
            declare_holder_caller_ask_landing(_HOLDER_LANDS),
        ):
            async with bind_execution_identity(None, bound_fingerprint=None, door="api:tools", owner=None):
                caller_binding = resolve_async_continuation("caller")
                user_binding = resolve_async_continuation("user")
    finally:
        reset_resume_continuation_tool(token)
    assert caller_binding.caller_ask_landing == _DOOR_CANNOT_LAND
    assert user_binding.caller_ask_landing == _DOOR_CANNOT_LAND
