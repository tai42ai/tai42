"""The caller-ask landing fact: the door's and the holder's declarations, the one read, the tool-set predicate,
the FAILED payload and the typed refusal signal.

These are the contract-owned, door-agnostic pieces every door and the skeleton's ask park seam read.
The pieces are proven here on their own, with no door and no engine, so another consumer can rely on
them as they are.
"""

from __future__ import annotations

import copy
import pickle
from collections.abc import Callable

import pytest

from tai42_contract.interactions import (
    CALLER_ASK_TOOL,
    CallerAskLanding,
    CallerAskNoLanding,
    RunTerminalFailed,
    binds_caller_ask,
    caller_ask_no_landing_outcome,
    current_caller_ask_landing,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    door_caller_ask_landing,
    restore_caller_ask_landing,
)


def test_binds_caller_ask_true_when_the_tool_is_named():
    assert binds_caller_ask([CALLER_ASK_TOOL]) is True
    assert binds_caller_ask({"echo", CALLER_ASK_TOOL}) is True


def test_binds_caller_ask_false_when_absent_or_unresolved():
    # An empty set names no tool; ``None`` is an unresolved run-time set; a string/bytes is not a
    # tool-name iterable — each is the truthful "does not bind it", never a guess.
    assert binds_caller_ask([]) is False
    assert binds_caller_ask(None) is False
    assert binds_caller_ask(CALLER_ASK_TOOL) is False
    assert binds_caller_ask(CALLER_ASK_TOOL.encode()) is False


def test_caller_ask_no_landing_outcome_names_the_door_and_the_tool():
    outcome = caller_ask_no_landing_outcome("chat")
    assert outcome["tai42:caller_ask_no_landing"] is True
    assert outcome["route"] == "chat"
    assert outcome["tool"] == CALLER_ASK_TOOL
    assert "reply/resume" in outcome["message"]
    assert "chat" in outcome["message"]


def test_caller_ask_landing_model_round_trips_through_json():
    landing = CallerAskLanding(can_land=True, label="chat")
    assert CallerAskLanding.model_validate_json(landing.model_dump_json()) == landing


def test_current_landing_is_none_without_a_declaration():
    assert current_caller_ask_landing() is None


def test_declare_sets_the_ambient_landing_and_resets_on_exit():
    landing = CallerAskLanding(can_land=False, label="chat")
    with declare_caller_ask_landing(landing):
        assert current_caller_ask_landing() == landing
    assert current_caller_ask_landing() is None


def test_declare_none_makes_no_claim():
    with declare_caller_ask_landing(None):
        assert current_caller_ask_landing() is None


def test_nested_declarations_restore_the_outer_value():
    outer = CallerAskLanding(can_land=True, label="outer")
    inner = CallerAskLanding(can_land=False, label="inner")
    with declare_caller_ask_landing(outer):
        with declare_caller_ask_landing(inner):
            assert current_caller_ask_landing() == inner
        assert current_caller_ask_landing() == outer
    assert current_caller_ask_landing() is None


def test_the_no_landing_signal_is_a_terminal_failure_carrying_the_outcome_and_its_text():
    signal = CallerAskNoLanding("chat")
    assert isinstance(signal, RunTerminalFailed)
    assert signal.outcome == caller_ask_no_landing_outcome("chat")
    assert str(signal) == caller_ask_no_landing_outcome("chat")["message"]
    assert signal.reply is None


def _pickle_round_trip(signal: CallerAskNoLanding) -> CallerAskNoLanding:
    return pickle.loads(pickle.dumps(signal))  # noqa: S301 - the bytes are this line's own pickle of the signal


@pytest.mark.parametrize(
    "rebuild",
    [_pickle_round_trip, copy.deepcopy, copy.copy],
    ids=["pickle", "deepcopy", "copy"],
)
def test_the_no_landing_signal_rebuilds_from_its_label_through_a_copy(
    rebuild: Callable[[CallerAskNoLanding], CallerAskNoLanding],
):
    signal = CallerAskNoLanding("chat")
    signal.add_note("raised at the door")
    rebuilt = rebuild(signal)
    assert type(rebuilt) is CallerAskNoLanding
    assert rebuilt.label == "chat"
    assert str(rebuilt) == str(signal)
    assert rebuilt.outcome == signal.outcome
    assert rebuilt.reply is None
    assert rebuilt.__notes__ == ["raised at the door"]


def test_the_no_landing_signal_restores_from_its_label():
    signal = CallerAskNoLanding("chat")
    restored = CallerAskNoLanding(signal.label)
    assert str(restored) == str(signal)
    assert restored.outcome == signal.outcome


def test_a_holders_declaration_outranks_the_doors_and_leaves_it_readable():
    door = CallerAskLanding(can_land=False, label="chat")
    holder = CallerAskLanding(can_land=True, label="holder")
    with declare_caller_ask_landing(door):
        with declare_holder_caller_ask_landing(holder):
            assert current_caller_ask_landing() == holder
            assert door_caller_ask_landing() == door
        assert current_caller_ask_landing() == door
        assert door_caller_ask_landing() == door


def test_a_door_declared_under_a_holder_does_not_displace_the_holder():
    # A resume re-declares the stored door under the resumer that waits for it: the resumer's stays in force.
    holder = CallerAskLanding(can_land=True, label="holder")
    stored = CallerAskLanding(can_land=False, label="chat")
    with declare_holder_caller_ask_landing(holder), declare_caller_ask_landing(stored):
        assert current_caller_ask_landing() == holder
        assert door_caller_ask_landing() == stored


def test_a_holder_declaring_none_makes_no_claim_over_the_door():
    with (
        declare_caller_ask_landing(CallerAskLanding(can_land=False, label="chat")),
        declare_holder_caller_ask_landing(None),
    ):
        assert current_caller_ask_landing() is None


def test_nested_holders_restore_the_outer_holder_then_the_door():
    door = CallerAskLanding(can_land=False, label="chat")
    outer = CallerAskLanding(can_land=True, label="outer")
    inner = CallerAskLanding(can_land=False, label="chat")
    with declare_caller_ask_landing(door), declare_holder_caller_ask_landing(outer):
        with declare_holder_caller_ask_landing(inner):
            assert current_caller_ask_landing() == inner
        assert current_caller_ask_landing() == outer
    assert current_caller_ask_landing() is None
    assert door_caller_ask_landing() is None


def test_a_restored_doors_declaration_is_in_force_past_any_holder_and_a_holder_inside_outranks_it_again():
    door, holder, inner = (CallerAskLanding(can_land=lands, label=lands_as) for lands, lands_as in _THREE)
    with declare_caller_ask_landing(None), declare_holder_caller_ask_landing(holder):
        with restore_caller_ask_landing(door):
            assert current_caller_ask_landing() == door
            assert door_caller_ask_landing() == door
            with declare_holder_caller_ask_landing(inner):
                assert current_caller_ask_landing() == inner
        with restore_caller_ask_landing(None):
            assert current_caller_ask_landing() is None
        assert current_caller_ask_landing() == holder
        assert door_caller_ask_landing() is None


_THREE = ((True, "door"), (False, "holder"), (True, "inner"))
