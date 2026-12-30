"""What a receiver that waits inline reads where the question it answered is nested in runs that wait: what the
outermost of them comes to, its end, its failure or its next question, which then goes to no door."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_SUCCEEDED,
    DeferredBinding,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
    reset_chained_resume,
    set_chained_resume,
)
from tai42_contract.presets import PresetParkStages
from tai42_contract.states import StateAttach, StateBinding
from tai42_contract.template import TemplatedText
from tai42_kit.interactions.park_index import Waiter

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.interactions import continuation as continuation_module
from tai42_skeleton.interactions import (
    continuation_frame,
    delivery_ladder,
    door_delivery,
    drive_end,
    park_turn_writes,
    received_run,
    run_end,
    waiter_doors,
)
from tai42_skeleton.interactions.run_completion import run_completion_id
from tai42_skeleton.interactions.waiter_frame import waiter_frame

from .._fakes.settled_attaches import settled
from .._interactions_store import configure_interactions_store
from ._continuation_support import bind_identity_without_authentication, make_wired
from ._neutral_driver import neutral_driver, park_seams
from ._waiting_runs import RECEIVERS_TURN, Asks, WaitingRuns, answer, door_of, routing_of

pytestmark = pytest.mark.usefixtures("park_drivers_isolated")

_BINDING = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".c"))])


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any) -> SimpleNamespace:
    configure_interactions_store(monkeypatch)
    bind_identity_without_authentication(monkeypatch)
    return make_wired(monkeypatch, fake_redis, fake_client_ctx)


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch, wired: SimpleNamespace) -> WaitingRuns:
    waiting = WaitingRuns(neutral_driver())
    monkeypatch.setattr(tai42_app, "_impl", SimpleNamespace(tools=waiting, interactions=park_seams()))
    return waiting


async def _x_waits_on_b(runs: WaitingRuns, **door: Any) -> None:
    """The run ``x`` waits for ``b``, which asks the question ``b``."""
    await runs.wait("x", door=door_of("x", **door))
    await runs.driver.park("b", waiter=Waiter(routing_of("x"), "rd-x"))


async def test_the_receiver_reads_the_end_of_the_run_that_waited_and_its_address_is_fired_nothing(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append({"status": "success"})

    assert await answer(wired, "b") == {"status": "success"}

    assert runs.fired == []
    assert not await wired.store.continuation_due_present(wired.fake, "b")
    assert await waiter_doors.waiter_door("x") is None


async def test_the_receiver_of_a_question_two_runs_deep_reads_the_outermost_runs_end(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await runs.wait("x")
    await runs.wait("y", on=routing_of("x"))
    await runs.driver.park("b", waiter=Waiter(routing_of("y"), "rd-y"))
    for run in ("b", "y", "x"):
        runs.acts[run].append(f"{run}'s end")

    assert await answer(wired, "b") == "x's end"

    assert runs.fired == []


async def test_the_receiver_reads_the_next_question_of_the_run_that_waited(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].extend([Asks("x-asks"), "x's end"])

    wait = await answer(wired, "b")

    assert isinstance(wait, SuspendedInteraction)
    assert wait.interaction_ids == ["x-asks"]
    assert not await wired.store.continuation_due_present(wired.fake, "b")
    assert await answer(wired, "x-asks") == "x's end"
    assert runs.fired == []


async def test_a_question_asked_again_under_the_receivers_own_run_still_brings_the_waiting_runs_end(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].extend([Asks("b-asks-again"), "b's end"])
    runs.acts["x"].append("x's end")

    assert isinstance(await answer(wired, "b", turn="rd-x"), SuspendedInteraction)
    assert await answer(wired, "b-asks-again", turn="rd-second-turn") == "x's end"

    assert runs.fired == []


async def test_the_receiver_reads_the_good_end_of_a_run_whose_call_failed(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append(RunFailed(outcome={"b": "failed"}))
    runs.acts["x"].append("x went on")

    assert await answer(wired, "b") == "x went on"

    assert not await wired.store.continuation_due_present(wired.fake, "b")


async def test_the_failed_end_of_the_run_that_waited_is_raised_to_the_receiver(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append(RunFailed(outcome={"x": "failed"}, reply="It failed."))

    with pytest.raises(RunTerminalFailed) as raised:
        await answer(wired, "b")

    failure = raised.value
    assert (failure.outcome, failure.reply, failure.run_delivery_id) == ({"x": "failed"}, "It failed.", "rd-x")
    assert runs.fired == []
    assert not await wired.store.continuation_due_present(wired.fake, "b")


async def test_a_run_of_another_door_that_waited_too_ends_at_its_own_door(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    await runs.wait("v")
    await runs.driver.index.buffer("b", "b", "b", await _told("go"), waiter=Waiter(routing_of("v"), "rd-v"))
    for run in ("b", "x", "v"):
        runs.acts[run].append(f"{run}'s end")

    assert await answer(wired, "b") == "x's end"

    assert runs.fired == [("v_address", PARK_COMPLETION_SUCCEEDED, "v's end")]


async def _told(value: str) -> dict[str, Any]:
    """The answer ``value`` as the platform hands it to a driver."""
    return await continuation_module._ask_answer_json("b", value, None, None)


async def test_the_waiting_runs_state_updates_are_made_once_over_its_end_and_the_questions_are_not(
    runs: WaitingRuns, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied: list[tuple[str, Any]] = []
    staged: list[Any] = []

    async def _apply(deferred: DeferredBinding | None, output: Any) -> None:
        if deferred is not None:
            applied.append((deferred.door_id, output))

    async def _stage(_stages: Any, result: Any) -> Any:
        staged.append(result)
        return result

    for module in (delivery_ladder, continuation_module, door_delivery):
        monkeypatch.setattr(module, "apply_deferred_binding", _apply)
    monkeypatch.setattr(run_end, "settle_by_stages", _stage)
    xs, questions = (
        DeferredBinding(attaches=settled(_BINDING), run_input={}, door_id=door, run_delivery_id=run)
        for door, run in (("xs-door", "rd-x"), ("questions-door", "rd-receiver"))
    )
    await _x_waits_on_b(runs, deferred_binding=xs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append("x's end")

    assert await answer(wired, "b", deferred_binding=questions, output_stages=PresetParkStages()) == "x's end"

    assert applied == [("xs-door", "x's end")]
    assert staged == []


def _raise() -> None:
    raise ConnectionError("the drive broke off")


def _cancel() -> None:
    task = asyncio.current_task()
    assert task is not None
    task.cancel()


@pytest.mark.parametrize(
    ("ends", "raised"), [(_raise, ConnectionError), (_cancel, asyncio.CancelledError)], ids=["a-raise", "a-cancel"]
)
async def test_an_end_the_receiver_never_read_goes_to_the_waiting_runs_address_once(
    runs: WaitingRuns, wired: SimpleNamespace, ends: Any, raised: type[BaseException]
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append("x's end")

    async def _breaks_off() -> None:
        ends()
        await asyncio.sleep(0)

    runs.answered = _breaks_off
    with pytest.raises(raised):
        await answer(wired, "b")

    assert runs.fired == [("x_address", PARK_COMPLETION_SUCCEEDED, "x's end")]
    assert await wired.store.continuation_due_present(wired.fake, "b")
    runs.answered = None
    await answer(wired, "b", received=False)
    assert runs.fired == [("x_address", PARK_COMPLETION_SUCCEEDED, "x's end")]
    assert not await wired.store.continuation_due_present(wired.fake, "b")


async def test_an_end_whose_receiver_fails_as_its_record_is_cleared_goes_to_the_waiting_runs_address(
    runs: WaitingRuns, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append("x's end")

    async def _out_of_reach(*_moved: Any) -> int:
        raise ConnectionError("the states store is out of reach")

    monkeypatch.setattr(park_turn_writes, "rekey_outcome_writes", _out_of_reach)

    with pytest.raises(ConnectionError, match="the states store is out of reach"):
        await answer(wired, "b")

    assert runs.fired == [("x_address", PARK_COMPLETION_SUCCEEDED, "x's end")]


async def test_a_wait_the_receiver_never_read_goes_to_no_address(runs: WaitingRuns, wired: SimpleNamespace) -> None:
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append(Asks("x-asks"))

    async def _breaks_off() -> None:
        _raise()

    runs.answered = _breaks_off
    with pytest.raises(ConnectionError, match="the drive broke off"):
        await answer(wired, "b")

    assert runs.fired == []


@pytest.mark.parametrize("asks", [False, True], ids=["ends", "asks-again"])
async def test_the_writes_the_waiting_run_holds_for_its_reply_follow_the_receivers_turn_once_the_record_is_cleared(
    runs: WaitingRuns, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, asks: bool
) -> None:
    moved: list[tuple[str, str, bool]] = []

    async def _rekey(from_turn: str, to_turn: str, _subject_keys: Any) -> int:
        moved.append((from_turn, to_turn, await wired.store.continuation_due_present(wired.fake, "b")))
        return 1

    monkeypatch.setattr(park_turn_writes, "rekey_outcome_writes", _rekey)
    await _x_waits_on_b(runs)
    runs.acts["b"].append("b's end")
    runs.acts["x"].append(Asks("x-asks") if asks else "x's end")

    await answer(wired, "b")

    assert moved == [("turn-asked", RECEIVERS_TURN, False), ("turn-x", RECEIVERS_TURN, False)]


async def test_a_receiver_that_is_a_run_reads_its_calls_end_and_the_waiting_runs_end_goes_to_its_door(
    runs: WaitingRuns, wired: SimpleNamespace
) -> None:
    await _x_waits_on_b(runs)
    await runs.wait("r")
    runs.acts["b"].append("b's end")
    runs.acts["x"].append("x's end")

    routed = set_chained_resume(routing_of("r"))
    try:
        assert await answer(wired, "b") == "b's end"
    finally:
        reset_chained_resume(routed)

    assert runs.fired == [("x_address", PARK_COMPLETION_SUCCEEDED, "x's end")]


@pytest.mark.parametrize("ends_with", ["b's end", Asks("b-asks-again"), RunFailed(outcome={"b": "failed"})])
async def test_an_end_taken_once_the_receiver_has_its_own_goes_to_the_waiting_runs_address(
    runs: WaitingRuns, wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, ends_with: Any
) -> None:
    await runs.wait("x")
    await runs.driver.park("b")
    runs.acts["b"].append(ends_with)
    nested: list[str] = []

    async def _x_ends_with_the_drive(*_owed: Any) -> None:
        async with waiter_frame("x"):
            await door_delivery.deliver_run_end("x's end", "x")
        nested.append("x")

    async def _nested_in_x(_question: str) -> list[str]:
        return ["x"]

    monkeypatch.setattr(drive_end, "_complete_owed_kills", _x_ends_with_the_drive)
    monkeypatch.setattr(received_run, "nesting_of_key", _nested_in_x)

    if isinstance(ends_with, RunFailed):
        with pytest.raises(RunTerminalFailed) as raised:
            await answer(wired, "b")
        assert raised.value.outcome == {"b": "failed"}
    elif isinstance(ends_with, Asks):
        assert isinstance(await answer(wired, "b"), SuspendedInteraction)
    else:
        assert await answer(wired, "b") == ends_with

    assert nested == ["x"]
    assert runs.fired == [("x_address", PARK_COMPLETION_SUCCEEDED, "x's end")]


@pytest.fixture
def refused(monkeypatch: pytest.MonkeyPatch) -> IdentityBindError:
    """The identity of the run that asked is refused; that of each run that waits is bound."""
    refusal = IdentityBindError(door="continuation", cause="its key is disabled")
    bind = continuation_frame.bind_execution_identity

    def _bind(identity: str, **named: Any) -> Any:
        if identity == "svc-key":
            raise refusal
        return bind(identity, **named)

    monkeypatch.setattr(continuation_frame, "bind_execution_identity", _bind)
    return refusal


async def test_a_run_ended_because_its_identity_is_refused_is_told_to_the_run_that_waits_which_goes_on(
    runs: WaitingRuns, wired: SimpleNamespace, refused: IdentityBindError
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["x"].append("x went on")

    await answer(wired, "b", received=False)

    ((given_up, failure),) = runs.driver.given_up
    assert (given_up, failure.message, failure.answer_abandoned) == ("b", str(refused), False)
    assert runs.fired == [("x_address", PARK_COMPLETION_SUCCEEDED, "x went on")]
    assert not await wired.store.continuation_due_present(wired.fake, "b")
    assert await wired.store.claim_outcome(wired.fake, run_completion_id("rd-receiver")) is None


async def test_the_receiver_of_a_run_whose_identity_is_refused_reads_what_the_waiting_run_comes_to(
    runs: WaitingRuns, wired: SimpleNamespace, refused: IdentityBindError
) -> None:
    await _x_waits_on_b(runs)
    runs.acts["x"].append("x went on")

    assert await answer(wired, "b") == "x went on"

    assert [run for run, _failure in runs.driver.given_up] == ["b"]
    assert runs.fired == []


async def test_a_run_whose_identity_is_refused_with_no_run_waiting_is_ended_by_its_driver_and_the_refusal_raised(
    runs: WaitingRuns, wired: SimpleNamespace, refused: IdentityBindError
) -> None:
    await runs.driver.park("b")

    with pytest.raises(IdentityBindError) as raised:
        await answer(wired, "b")

    assert raised.value is refused
    assert [run for run, _failure in runs.driver.given_up] == ["b"]
    assert not await wired.store.continuation_due_present(wired.fake, "b")
