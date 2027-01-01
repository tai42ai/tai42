"""The door of a run read as one value: its facts, none outside a run, what a stored one rebuilds to, and the door
and the holder's declaration a chained dispatch is made with."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    DeferredBinding,
    DeliveryAddress,
    RunDoor,
    RunFollowUp,
    chained_door,
    chained_holder_landing,
    current_deferred_binding,
    current_follow_up,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    deferred_binding_scope,
    follow_up_scope,
    set_resume_continuation_tool,
)
from tai42_contract.interactions.chained_resume import reset_chained_resume, set_chained_resume
from tai42_contract.interactions.run_door_view import current_run_door
from tai42_contract.ownership import RecordFrame
from tai42_contract.states import SettledAttach, StateContext, StateSubject
from tai42_contract.states.context import current_state_context, state_context
from tai42_contract.tools import RunDelivery, run_delivery

_ADDRESS = DeliveryAddress(tool="tell", context={"at": "there"})
_ABOUT = StateContext(door="chat", candidates=None, thread="th", actor="alice")
_LANDS = CallerAskLanding(can_land=True, label="chat")
_FRAMES = (RecordFrame(kind="presets", name="summary"),)
_FOLLOW_UP = RunFollowUp(tool="next", context={"to": "there"})
_ROUTING = ChainedResume(delivery_tool="deliver", chain_key="tai42:chained-park:k", asked_by=())


@pytest.fixture(autouse=True)
def identity() -> Iterator[list[tuple[str, str] | None]]:
    """The execution identity the app says is bound, the last of the list."""
    bound: list[tuple[str, str] | None] = [("alice", "fp")]
    interactions = SimpleNamespace(current_fire_identity=lambda: bound[-1], run_record_frames=lambda: _FRAMES)
    with tai42_app.bound(SimpleNamespace(interactions=interactions)):
        yield bound


def _binding(run_input: dict[str, Any]) -> DeferredBinding:
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t1")
    attach = SettledAttach(state="status", subject=subject, updates=[])
    return DeferredBinding(run_delivery_id="run", door_id="chat", attaches=[attach], run_input=run_input)


def test_outside_any_run_there_is_no_door() -> None:
    with state_context(_ABOUT), deferred_binding_scope(_binding({})) as in_force:
        assert current_run_door() is None
    assert in_force.taken is False


def test_a_run_with_nothing_but_its_id_has_a_door_with_nothing_else(identity: list[Any]) -> None:
    identity.append(None)
    with run_delivery(RunDelivery("run", None)):
        assert current_run_door() == RunDoor(
            run_delivery_id="run",
            delivery=None,
            identity=None,
            fingerprint=None,
            deferred_binding=None,
            state_context=None,
            caller_ask_landing=None,
            record_frames=_FRAMES,
            follow_up=None,
        )


def test_the_door_is_the_runs_own_and_takes_its_binding_with_a_copy_of_the_input() -> None:
    live = {"a": 1}
    refused = CallerAskLanding(can_land=False, label="holder")
    with (
        run_delivery(RunDelivery("run", _ADDRESS)),
        state_context(_ABOUT),
        declare_caller_ask_landing(_LANDS),
        declare_holder_caller_ask_landing(refused),
        deferred_binding_scope(_binding(live)) as in_force,
        follow_up_scope(_FOLLOW_UP),
    ):
        door = current_run_door()
    live["a"] = 2

    assert in_force.taken is True
    assert door is not None
    assert door == RunDoor(
        run_delivery_id="run",
        delivery=_ADDRESS,
        identity="alice",
        fingerprint="fp",
        deferred_binding=_binding({"a": 1}),
        state_context=_ABOUT,
        caller_ask_landing=_LANDS,
        record_frames=_FRAMES,
        follow_up=_FOLLOW_UP.model_copy(update={"run_delivery_id": "run"}),
    )
    assert RunDoor.model_validate(door.model_dump(mode="json")) == door


def test_a_binding_and_a_state_context_stand_for_their_span_alone() -> None:
    outer = _binding({"a": 1})
    with deferred_binding_scope(outer), state_context(_ABOUT):
        with deferred_binding_scope(None):
            assert current_deferred_binding() is None
        assert current_deferred_binding() == outer
        assert current_state_context() == _ABOUT
    assert current_deferred_binding() is None
    assert current_state_context() is None


def test_a_chained_dispatch_carries_the_dispatching_runs_door_and_takes_its_binding_only_where_it_is_stored() -> None:
    held = CallerAskLanding(can_land=True, label="holder")
    theirs = _binding({"theirs": True})
    with (
        run_delivery(RunDelivery("run", _ADDRESS)),
        state_context(_ABOUT),
        declare_caller_ask_landing(_LANDS),
        declare_holder_caller_ask_landing(held),
        deferred_binding_scope(_binding({"a": 1})) as in_force,
    ):
        token = set_chained_resume(_ROUTING)
        try:
            with (
                run_delivery(RunDelivery("answered", None)),
                deferred_binding_scope(theirs) as answered,
                declare_holder_caller_ask_landing(None),
                state_context(_ABOUT.model_copy(update={"actor": "bob"})),
            ):
                set_resume_continuation_tool("nested")
                assert in_force.taken is False
                assert chained_holder_landing() == held
                door = chained_door()
        finally:
            reset_chained_resume(token)

    assert (in_force.taken, answered.taken) == (True, False)
    assert door is not None
    assert (door.run_delivery_id, door.identity, door.deferred_binding) == ("run", "alice", _binding({"a": 1}))
    assert (door.delivery, door.state_context, door.caller_ask_landing) == (_ADDRESS, _ABOUT, _LANDS)


def test_a_dispatch_nothing_waits_on_and_one_of_no_run_carry_no_door() -> None:
    assert (chained_door(), chained_holder_landing()) == (None, None)
    unrouted = set_chained_resume(None)
    try:
        assert (chained_door(), chained_holder_landing()) == (None, None)
    finally:
        reset_chained_resume(unrouted)
    token = set_chained_resume(_ROUTING)
    try:
        assert chained_door() is None
    finally:
        reset_chained_resume(token)


def test_a_follow_up_names_its_run_whoever_goes_on_with_it() -> None:
    assert current_follow_up() is None
    with run_delivery(RunDelivery("run", None)), follow_up_scope(_FOLLOW_UP):
        kept = current_follow_up()
    assert kept == RunFollowUp(tool="next", context={"to": "there"}, run_delivery_id="run")
    with run_delivery(RunDelivery("answering", None)), follow_up_scope(kept):
        assert current_follow_up() == kept
        with follow_up_scope(None):
            assert current_follow_up() is None
    assert current_follow_up() is None
