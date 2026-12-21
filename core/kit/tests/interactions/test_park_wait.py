"""The kit's acts on who waits for a step, over two neutral drivers whose runs wait on each other's steps."""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    CallerAskLanding,
    ChainedResume,
    ResumeHandedOff,
    RunEnd,
    RunFailed,
    SuspendedInteraction,
    current_caller_ask_landing,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    reset_chained_resume,
    reset_drive_redelivery,
    reset_resume_continuation_tool,
    reset_resumed_lineage,
    set_chained_resume,
    set_drive_redelivery,
    set_resume_continuation_tool,
    set_resumed_lineage,
)
from tai42_contract.tools import RunDelivery, run_delivery

from tai42_kit.interactions import park_drivers
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure, ParkKillOwnerMissingError
from tai42_kit.interactions.park_index import (
    BarrierFieldsUnreadError,
    BarrierNotFoundError,
    DriveInProgressError,
    MemberAnsweredError,
    ResolutionMissingError,
    ResolutionRecord,
    StepFields,
    WaitCycleError,
    Waiter,
)
from tai42_kit.interactions.park_wait import (
    WaiterNotParkedError,
    bound_waiter,
    deliver_end,
    give_up,
    grow_waiters,
    held_landing,
    kill,
)

from ._park_drivers_support import NeutralDriver, Platform

K1, K2, K3, K4 = (f"tai42:chained-park:k{n}" for n in (1, 2, 3, 4))


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch, horizon_app: None) -> Iterator[Platform]:
    monkeypatch.setattr(park_drivers, "_park_drivers", [])
    platform = Platform()
    redelivery = set_drive_redelivery(True)
    try:
        with tai42_app.bound(platform.app()):
            yield platform
    finally:
        reset_drive_redelivery(redelivery)


@pytest.fixture
def one(platform: Platform, make_index: Callable[[str], Any]) -> NeutralDriver:
    return platform.register(NeutralDriver(make_index("probe:one"), "one_resume"))


@pytest.fixture
def two(platform: Platform, make_index: Callable[[str], Any]) -> NeutralDriver:
    return platform.register(NeutralDriver(make_index("probe:two"), "two_resume"))


@contextlib.contextmanager
def _waiting_inline(routing: ChainedResume | None) -> Iterator[None]:
    """Answer inside for a caller that waits for the drive's return, a run of ``routing`` where one is given."""
    redelivery = set_drive_redelivery(False)
    token = set_chained_resume(routing)
    try:
        yield
    finally:
        reset_chained_resume(token)
        reset_drive_redelivery(redelivery)


@contextlib.contextmanager
def _nested_in(*chain_keys: str) -> Iterator[None]:
    """Be a run nested in the chained calls ``chain_keys``, outermost first."""
    token = set_resumed_lineage(chain_keys)
    try:
        yield
    finally:
        reset_resumed_lineage(token)


async def end_of(driver: NeutralDriver, thread_id: str, value: Any = "done", *, step: str | None = None) -> Any:
    """End ``thread_id``'s step ``step``, its first where none is given, as its run's own drive does; its record."""
    async with driver.index.claim(thread_id, step or thread_id) as lease:
        barrier = await driver.index.read_barrier(thread_id, step or thread_id)
        assert barrier is not None
        return await driver.index.finalize(lease, member_ids=list(barrier.expected), resolution="terminal", value=value)


def _failure(*, abandoned: bool = False) -> ParkGiveUpFailure:
    return ParkGiveUpFailure({"status": "error"}, "gone", "Gone", ErrorKind.UNKNOWN, False, abandoned)


# --- deliver --------------------------------------------------------------------------------------


async def test_an_end_reaches_its_waiter_once_and_a_second_delivery_fires_nothing(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1], under="outer")
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    record = await end_of(one, "s")
    assert [waiter.chain_key for waiter in record.waiters] == [K1]
    assert record.under == K1

    assert await deliver_end(one.index, record) == ResumeHandedOff()
    again = await one.index.read_resolution("s", "s")
    assert again is not None
    assert again.served == {K1}
    assert again.returned == (ResumeHandedOff(),)
    assert await deliver_end(one.index, again) == ResumeHandedOff()
    assert [(key, payload["status"], payload["result"]) for key, payload in platform.fired] == [
        (K1, PARK_COMPLETION_SUCCEEDED, "done")
    ]
    assert platform.admitted == [("outer", K1)]
    assert platform.nested == [("outer",)]
    assert platform.delivered == [(RunEnd(run_delivery_id="outer", result={"run": "w", "got": {K1: "done"}}), K1)]


async def test_a_fire_that_raises_is_fired_again_and_those_served_before_it_are_not(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w1", [K1])
    await two.park("w2", [K2])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2))
    record = await end_of(one, "s")
    platform.raise_once.add(K2)

    with pytest.raises(ConnectionError):
        await deliver_end(one.index, record)
    replay = await one.index.read_resolution("s", "s")
    assert replay is not None
    assert replay.served == {K1}
    assert replay.returned is None
    assert await deliver_end(one.index, replay) == "done"

    assert [key for key, _payload in platform.fired] == [K1, K2, K2]
    assert [end["run"] for end, _door in platform.delivered] == ["w1", "w2"]
    last = await one.index.read_resolution("s", "s")
    assert last is not None
    assert last.returned == ("done",)
    assert await deliver_end(one.index, last) == "done"
    assert len(platform.fired) == 3


async def test_an_answer_adds_its_waiter_in_its_own_write_and_once_per_key(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["a", "b"])
    await one.index.buffer("s", "s", "a", 1, waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "a", 1, waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "b", 2, waiter=two.waiter(K1, run="run-other"))
    await one.index.buffer("s", "s", "b", 2, waiter=two.waiter(K2))

    barrier = await one.index.read_barrier("s", "s")
    assert barrier is not None
    assert barrier.waiters == (two.waiter(K1), two.waiter(K2))
    assert barrier.outputs == {"a": 1, "b": 2}


async def test_an_answer_of_a_run_the_step_waits_for_is_refused_and_writes_nothing(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("x", [K1, "q"])

    with _nested_in(K1), pytest.raises(WaitCycleError, match=K1):
        await one.index.buffer("x", "x", "q", "a", waiter=two.waiter(K3))

    barrier = await one.index.read_barrier("x", "x")
    assert barrier is not None
    assert (barrier.outputs, barrier.waiters) == ({}, ())
    assert await one.index.read_waited_step(K3) is None


async def test_an_answerer_refused_for_the_circle_it_would_close_leaves_no_door(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("x", [K1, "q"])

    with (
        run_delivery(RunDelivery("answering", None)),
        _nested_in(K1),
        _waiting_inline(two.waiter(K3).routing),
        pytest.raises(WaitCycleError, match=K1),
    ):
        await one.answer("q", "a")

    assert list(platform.doors) == platform.forgotten == [K3]


@pytest.mark.parametrize("waits_already", [False, True], ids=["a-newcomer", "one-that-waits-already"])
async def test_an_answerer_refused_for_another_answer_given_before_keeps_a_door_only_where_it_waits_already(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, waits_already: bool
) -> None:
    await one.park("x", ["p", "q", "r"])
    await one.answer("q", "first")

    with run_delivery(RunDelivery("answering", None)), _waiting_inline(two.waiter(K3).routing):
        if waits_already:
            await one.answer("p", "its own")
        with pytest.raises(MemberAnsweredError, match="'q'"):
            await one.answer("q", "second")

    barrier = await one.index.read_barrier("x", "x")
    assert barrier is not None
    assert barrier.outputs["q"] == "first"
    assert [waiter.chain_key for waiter in barrier.waiters] == ([K3] if waits_already else [])
    assert platform.forgotten == ([] if waits_already else [K3])


async def test_an_answer_is_taken_where_the_step_waits_for_no_run_its_giver_is_nested_in(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("x", [K1, K2, "q", "r"])
    await one.index.buffer("x", "x", K1, "ended")

    with _nested_in(K1, "outer"):
        await one.index.buffer("x", "x", "q", "a", waiter=two.waiter(K3))
    with _nested_in(K2):
        await one.index.buffer("x", "x", K2, "b", waiter=two.waiter(K4))
    await one.index.buffer("x", "x", "r", "c")

    barrier = await one.index.read_barrier("x", "x")
    assert barrier is not None
    assert len(barrier.waiters) == 2
    assert not barrier.open_members()


async def test_a_receiver_reads_the_end_while_a_waiter_not_parked_yet_is_left_owed_to_the_platform(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w2", [K2])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K3))
    record = await end_of(one, "s")

    with _waiting_inline(two.waiter(K3).routing):
        assert await deliver_end(one.index, record) == "done"
    assert platform.owed == 1
    left = await one.index.read_resolution("s", "s")
    assert left is not None
    assert (left.served, left.returned) == ({K2}, (ResumeHandedOff(),))

    await two.park("w", [K1, K3])
    assert await deliver_end(one.index, left) == ResumeHandedOff()
    assert [end for end, _key in platform.delivered if end["run"] == "w"] == [
        {"run": "w", "got": {K1: "done", K3: "done"}}
    ]
    assert platform.owed == 1


@pytest.mark.parametrize("under", [None, K3], ids=["outermost", "a-call"])
async def test_an_end_a_receiver_took_is_not_delivered_again_where_a_late_waiter_went_on_without_it(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, under: str | None
) -> None:
    await one.park("s", ["q"], waiter=two.waiter(K1), under=under)
    record = await end_of(one, "s")
    with _waiting_inline(None):
        await deliver_end(one.index, record)
    await two.index.detach([K1], expiry_ats=[None])

    left = await one.index.read_resolution("s", "s")
    assert left is not None

    assert await deliver_end(one.index, left) == ResumeHandedOff()
    assert (platform.fired, platform.delivered) == ([], [])


async def test_what_a_driver_notes_on_an_end_reaches_the_runs_of_that_driver_alone(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("w", [K1])
    await two.park("w2", [K2])
    await one.park("s", ["q"], waiter=one.waiter(K1))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2))
    notes = {"documents": ["d1"]}

    async with one.index.claim("s", "s") as lease:
        record = await one.index.finalize(lease, member_ids=["q"], resolution="terminal", value="done", notes=notes)
    assert record.notes == notes
    assert await one.index.read_resolution("s", "s") == record
    await deliver_end(one.index, record)

    assert [(key, payload.get("notes")) for key, payload in platform.fired] == [(K1, notes), (K2, None)]
    assert "notes" not in platform.fired[1][1]


async def test_a_waiter_not_parked_yet_raises_and_the_next_attempt_delivers(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], waiter=two.waiter(K1))
    record = await end_of(one, "s")

    with pytest.raises(WaiterNotParkedError):
        await deliver_end(one.index, record)
    await two.park("w", [K1])
    assert await deliver_end(one.index, record) == "done"
    assert platform.delivered == [({"run": "w", "got": {K1: "done"}}, K1)]


async def test_a_released_waiter_is_served_untold_and_the_end_is_the_runs_own_under_its_key(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.index.detach([K1])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    record = await end_of(one, "s", RunFailed(outcome={"bad": True}))

    end = await deliver_end(one.index, record)

    assert end == RunFailed(outcome={"bad": True}, run_delivery_id=K1)
    assert (platform.fired, platform.delivered) == ([], [])
    served = await one.index.read_resolution("s", "s")
    assert served is not None
    assert served.served == {K1}
    await two.index.detach([K2])
    await one.park("t", ["r"], waiter=two.waiter(K2), under=K2)
    assert await deliver_end(one.index, await end_of(one, "t")) == RunEnd(run_delivery_id=K2, result="done")


async def test_a_step_with_no_waiter_hands_back_its_own_end(one: NeutralDriver) -> None:
    await one.park("s", ["q"])
    assert await deliver_end(one.index, await end_of(one, "s")) == "done"


async def test_an_aborted_end_reaches_its_waiters_as_failed(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    async with one.index.claim("s", "s") as lease:
        record = await one.index.finalize(
            lease, member_ids=["q"], resolution="aborted", value=RunFailed(outcome={"aborted": "s"})
        )

    end = await deliver_end(one.index, record)

    assert platform.fired == [(K1, {"chain_token": K1, "result": {"aborted": "s"}, "status": PARK_COMPLETION_FAILED})]
    assert end == RunFailed(outcome={"aborted": "s"})
    assert platform.delivered == [({"run": "w", "got": {K1: {"failed": {"aborted": "s"}}}}, K1)]


async def test_a_call_one_waiter_went_on_without_owes_its_end_to_the_one_told(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.index.detach([K1])
    await two.park("w", [K2])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2))

    assert await deliver_end(one.index, await end_of(one, "s")) == ResumeHandedOff()
    assert [key for key, _payload in platform.fired] == [K2]


async def test_the_end_of_each_waiter_goes_to_its_own_door(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    for thread_id, key in (("w1", K1), ("w2", K2), ("w3", K3)):
        await two.park(thread_id, [key])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2, run="run-other"))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K3, run=None))

    assert await deliver_end(one.index, await end_of(one, "s")) == "done"

    assert [(end["run"], at) for end, at in platform.delivered] == [("w1", K1), ("w2", K2), ("w3", K3)]
    assert platform.frames == [K1, K2, K3]
    assert platform.forgotten == [K1, K2, K3]


async def test_a_waiter_that_waits_on_is_delivered_nothing(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1, "asked"])
    await one.park("s", ["q"], waiter=two.waiter(K1))

    await deliver_end(one.index, await end_of(one, "s"))

    assert [key for key, _payload in platform.fired] == [K1]
    assert platform.delivered == []
    assert (await one.index.read_resolution("s", "s")).served == {K1}  # type: ignore[union-attr]


async def test_a_waiter_that_waits_inline_reads_the_end_and_is_neither_fired_nor_marked(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    with _waiting_inline(two.waiter(K2).routing):
        end = await one.answer("q", "the answer")

    assert end == RunEnd(run_delivery_id=None, result={"run": "s", "got": {"q": "the answer"}})
    assert [key for key, _payload in platform.fired] == [K1]
    record = await one.index.read_resolution("s", "s")
    assert record is not None
    assert (record.served, record.returned) == ({K1}, None)


@pytest.mark.parametrize("key_now", ["parked", "detached", "absent"])
async def test_a_receiver_its_end_never_reached_is_fired_by_what_its_key_says(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, key_now: str
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    platform.raise_once.add(K1)
    with _waiting_inline(two.waiter(K2).routing), pytest.raises(ConnectionError):
        await one.answer("q", "the answer")
    if key_now == "parked":
        await two.park("r", [K2])
    if key_now == "detached":
        await two.index.detach([K2])

    if key_now == "absent":
        with pytest.raises(WaiterNotParkedError):
            await one.answer("q", "the answer")
        await two.park("r", [K2])
    assert await one.answer("q", "the answer") == ResumeHandedOff()

    told = [K1, K1] if key_now == "detached" else [K1, K1, K2]
    assert [key for key, _payload in platform.fired] == told
    assert (await one.index.read_resolution("s", "s")).served == {K1, K2}  # type: ignore[union-attr]


async def test_a_receiver_that_is_no_waiter_reads_the_end_of_the_call_it_answered(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    await two.park("v", [K2])
    await one.park("t", ["r"], waiter=two.waiter(K2), under=K2)
    done, failed = await end_of(one, "s"), await end_of(one, "t", RunFailed(outcome={"bad": True}))

    with _waiting_inline(None):
        assert await deliver_end(one.index, done) == RunEnd(run_delivery_id=None, result="done")
        assert await deliver_end(one.index, failed) == RunFailed(outcome={"bad": True})

    assert [key for key, _payload in platform.fired] == [K1, K2]
    assert [end["run"] for end, _door in platform.delivered] == ["w", "v"]
    assert (await one.index.read_resolution("s", "s")).returned == (ResumeHandedOff(),)  # type: ignore[union-attr]


async def test_a_waiter_that_drives_now_turns_the_fire_away_and_the_next_delivery_lands(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    record = await end_of(one, "s")

    async with two.index.claim("w", "w"):
        with pytest.raises(DriveInProgressError):
            await deliver_end(one.index, record)
    assert await deliver_end(one.index, record) == "done"

    assert platform.delivered == [({"run": "w", "got": {K1: "done"}}, K1)]


async def test_two_runs_that_wait_on_each_others_calls_are_each_told_once(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("x", [K1, K2])
    await two.park("h", [K3], waiter=one.waiter(K1), under=K1)
    await two.park("c", ["q"], waiter=one.waiter(K2), under=K2)
    with _waiting_inline(two.waiter(K3).routing):
        await two.index.buffer("c", "c", "q", "a", waiter=await bound_waiter(None))

    assert await deliver_end(two.index, await end_of(two, "c")) == ResumeHandedOff()

    assert [key for key, _payload in platform.fired] == [K2, K3, K1]
    assert [end["run"] for end, _door in platform.delivered] == ["x"]


# --- an answer of a question answered before ------------------------------------------------------


async def test_a_second_answerer_of_a_step_whose_run_parked_again_waits_for_the_new_step(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"])
    wait = await one.park_again("s", "next", ["q2"], None)

    with _waiting_inline(two.waiter(K1).routing):
        assert await one.answer("q", "again") == wait

    barrier = await one.index.read_barrier("s", "next")
    assert barrier is not None
    assert (barrier.waiters, barrier.outputs) == ((Waiter(two.waiter(K1).routing),), {})
    assert await one.index.read_waited_step(K1) == ("s", "next")
    await one.answer("q2", "a")
    assert [(key, payload["result"]) for key, payload in platform.fired] == [(K1, {"run": "s", "got": {"q2": "a"}})]


async def test_a_second_answerer_is_led_through_every_step_the_run_left_to_the_one_it_stands_on(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"])
    await one.park_again("s", "next", ["q2"], None)
    wait = await one.park_again("s", "last", ["q3"], None, over="next")

    with _waiting_inline(two.waiter(K1).routing):
        assert await one.answer("q", "again") == wait
    assert await one.index.read_waited_step(K1) == ("s", "last")


async def test_a_second_answerer_of_a_run_that_ended_since_it_parked_again_reads_its_end(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"])
    await one.park_again("s", "next", ["q2"], None)
    await end_of(one, "s", step="next")

    with _waiting_inline(two.waiter(K1).routing):
        assert await one.answer("q", "again") == "done"
    assert (platform.fired, platform.doors) == ([], {})


async def test_a_second_answerer_whose_step_ends_as_it_is_written_reads_the_end(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.park("s", ["q"])
    await one.park_again("s", "next", ["q2"], None)
    add_waiter = one.index.add_waiter

    async def _too_late(thread_id: str, step: str, waiter: Waiter) -> None:
        await end_of(one, thread_id, step=step)
        await add_waiter(thread_id, step, waiter)

    monkeypatch.setattr(one.index, "add_waiter", _too_late)

    with _waiting_inline(two.waiter(K1).routing):
        assert await one.answer("q", "again") == "done"
    assert platform.fired == []


async def test_a_second_answerer_nested_in_a_call_the_new_step_waits_for_is_refused_and_leaves_no_door(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"])
    await one.park_again("s", "next", [K2, "q2"], None)

    with _nested_in(K2), _waiting_inline(two.waiter(K1).routing), pytest.raises(WaitCycleError, match=K2):
        await one.answer("q", "again")

    barrier = await one.index.read_barrier("s", "next")
    assert barrier is not None
    assert barrier.waiters == ()
    assert await one.index.read_waited_step(K1) is None
    assert platform.forgotten == [K1]


@pytest.mark.usefixtures("platform")
async def test_a_waiter_is_added_once_and_to_a_step_that_stands_alone(one: NeutralDriver, two: NeutralDriver) -> None:
    await one.park("s", [K2, "q"])
    await one.index.buffer("s", "s", K2, "ended")

    with _nested_in(K2):
        await one.index.add_waiter("s", "s", two.waiter(K1))
        await one.index.add_waiter("s", "s", two.waiter(K1, run="run-other"))
    with pytest.raises(BarrierNotFoundError):
        await one.index.add_waiter("gone", "gone", two.waiter(K1))

    barrier = await one.index.read_barrier("s", "s")
    assert barrier is not None
    assert barrier.waiters == (two.waiter(K1),)


# --- a waiter whose identity is refused -----------------------------------------------------------


async def test_a_waiter_whose_identity_is_refused_ends_failed_at_once_and_is_never_told_again(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    platform.refused.add(K1)
    await two.park("w", [K1])
    await two.park("v", [K2])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2))
    record = await end_of(one, "s")

    assert await deliver_end(one.index, record) == "done"

    assert two.given_up == ["w"]
    [(end, chain_key, refusal)] = platform.unbound
    assert (chain_key, refusal) == (K1, f"{K1} is refused")
    assert isinstance(end, RunFailed)
    assert end.outcome["error"] == f"{K1} is refused"
    assert [key for key, _payload in platform.fired] == [K2]
    assert platform.forgotten == [K1, K2]
    left = await one.index.read_resolution("s", "s")
    assert left is not None
    assert left.served == {K1, K2}
    await deliver_end(one.index, left)
    assert (two.given_up, len(platform.unbound)) == (["w"], 1)


async def test_the_failure_of_a_waiter_whose_identity_is_refused_is_told_the_run_that_waits_for_it(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    platform.refused.add(K1)
    await one.park("v", [K2])
    await two.park("w", [K1], waiter=one.waiter(K2), under=K2)
    await one.park("s", ["q"], waiter=two.waiter(K1))

    with _waiting_inline(None):
        assert await deliver_end(one.index, await end_of(one, "s")) == "done"

    assert [(key, payload["status"]) for key, payload in platform.fired] == [(K2, PARK_COMPLETION_FAILED)]
    assert platform.unbound == []


async def test_a_note_of_what_is_delivered_on_a_record_that_is_gone_raises_and_writes_nothing(
    one: NeutralDriver,
) -> None:
    with pytest.raises(ResolutionMissingError):
        await one.index.note_returned(ResolutionRecord("s", "s", "terminal", "done"), "done")
    assert await one.index.read_resolution("s", "s") is None


async def test_a_served_mark_on_a_record_that_is_gone_raises(one: NeutralDriver) -> None:
    with pytest.raises(ResolutionMissingError):
        await one.index.mark_served(ResolutionRecord("s", "s", "terminal", "done"), K1)


# --- park and grow --------------------------------------------------------------------------------

_SOON = datetime(2031, 1, 1, tzinfo=UTC)
_LATER = _SOON + timedelta(days=3)


async def test_a_waiter_takes_the_deadline_of_the_step_it_waits_for_as_it_parks(
    one: NeutralDriver, fake_redis: Any
) -> None:
    await one.park("s", ["q"], deadline=_LATER)
    waits = StepFields("s", "s", {}, must_stand=False, deadline_for=K1)
    await one.park("w", [K1], deadline=_SOON, other_steps=(waits,), entry_ttl=5)

    barrier = await one.index.read_barrier("w", "w")
    assert barrier is not None
    assert barrier.deadlines == {K1: _LATER}
    assert await fake_redis.ttl(one.index.entry_key(K1)) >= await fake_redis.ttl(one.index.barrier_key("s", "s")) - 1

    bounded = StepFields("s", "s", {}, must_stand=False, deadline_for=K2, at_most=_SOON + timedelta(days=1))
    await one.park("v", [K2], deadline=_SOON, other_steps=(bounded,))
    gone = StepFields("gone", "gone", {}, must_stand=False, deadline_for=K3)
    await one.park("u", [K3], deadline=_SOON, other_steps=(gone,))
    assert (await one.index.read_barrier("v", "v")).deadlines == {K2: _SOON + timedelta(days=1)}  # type: ignore[union-attr]
    assert (await one.index.read_barrier("u", "u")).deadlines == {K3: _SOON}  # type: ignore[union-attr]


async def test_a_re_park_keeps_the_steps_waiters_and_its_record_lists_none(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    from tai42_kit.interactions.park_index import ReplacedStep

    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    async with one.index.claim("s", "s") as lease:
        await one.index.persist(
            thread_id="s",
            step="next",
            entries={"q2": {"run": "s"}},
            expected={"q2": None},
            deadlines={"q2": None},
            entry_ttl={"q2": 1000},
            barrier_ttl=2000,
            replaces=ReplacedStep(lease, ["q"], "parked again"),
            waiter=two.waiter(K2),
        )

    barrier = await one.index.read_barrier("s", "next")
    assert barrier is not None
    assert barrier.waiters == (two.waiter(K1), two.waiter(K2))
    assert barrier.under == K1
    suspended = await one.index.read_resolution("s", "s")
    assert suspended is not None
    assert (suspended.resolution, suspended.waiters) == ("suspended", ())


async def test_a_later_deadline_grows_each_waiter_and_theirs_and_an_earlier_one_grows_nothing(
    platform: Platform, one: NeutralDriver, two: NeutralDriver, fake_redis: Any
) -> None:
    await one.park("ww", [K2], deadline=_SOON)
    await two.park("w", [K1], deadline=_SOON, waiter=one.waiter(K2))
    await one.park("s", ["q"], deadline=_SOON, waiter=two.waiter(K1))
    before = await fake_redis.ttl(two.index.entry_key(K1))

    await grow_waiters(one.index, "s", "s", _LATER)

    assert (await two.index.read_barrier("w", "w")).deadlines == {K1: _LATER}  # type: ignore[union-attr]
    assert (await one.index.read_barrier("ww", "ww")).deadlines == {K2: _LATER}  # type: ignore[union-attr]
    assert await fake_redis.ttl(two.index.entry_key(K1)) > before
    until = _LATER + timedelta(seconds=500)
    assert (two.kept, one.kept) == ([("w", until)], [("ww", until)])
    assert platform.waits == [(K1, _LATER), (K2, _LATER)]

    await grow_waiters(one.index, "s", "s", _SOON)
    assert (two.kept, one.kept) == ([("w", until)], [("ww", until)])
    assert (await two.index.read_barrier("w", "w")).deadlines == {K1: _LATER}  # type: ignore[union-attr]


async def test_a_waiters_growth_stops_at_its_drivers_bound(one: NeutralDriver, two: NeutralDriver) -> None:
    two.bound = _SOON + timedelta(days=1)
    await two.park("w", [K1], deadline=_SOON)
    await one.park("s", ["q"], waiter=two.waiter(K1))

    await grow_waiters(one.index, "s", "s", _LATER)

    assert (await two.index.read_barrier("w", "w")).deadlines == {K1: two.bound}  # type: ignore[union-attr]


async def test_the_replay_of_a_re_park_makes_up_a_growth_that_was_lost(one: NeutralDriver, two: NeutralDriver) -> None:
    await two.park("w", [K1], deadline=_SOON)
    await one.park("s", ["q"], deadline=_SOON, waiter=two.waiter(K1))
    two.keep_raises = ConnectionError("the thread's store is out of reach")
    with pytest.raises(ConnectionError):
        await one.park_again("s", "next", ["q2"], _LATER)
    two.keep_raises = None

    waits = await one.answer("q", "the answer again")

    assert waits == SuspendedInteraction(interaction_id="q2", expiry_at=_LATER, interaction_ids=["q2"])
    assert (await two.index.read_barrier("w", "w")).deadlines == {K1: _LATER}  # type: ignore[union-attr]
    assert two.kept == [("w", _LATER + timedelta(seconds=500))]


# --- give up --------------------------------------------------------------------------------------


async def test_a_give_up_on_a_resolved_step_delivers_its_recorded_end(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await end_of(one, "s", "ended well")

    end = await give_up("q", _failure())

    assert end == "ended well"
    assert platform.delivered == [({"run": "w", "got": {K1: "ended well"}}, K1)]
    assert one.given_up == []


async def test_a_give_up_on_a_live_step_ends_it_by_its_driver_then_delivers(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1))

    end = await give_up("q", _failure())

    assert one.given_up == ["s"]
    assert end == RunFailed(outcome={"given_up": "s", "status": "error"})
    assert platform.delivered == [({"run": "w", "got": {K1: {"failed": {"given_up": "s", "status": "error"}}}}, K1)]
    assert await give_up("nobody", _failure()) is None


async def test_before_the_bound_a_give_up_whose_fire_raises_lets_the_raise_go(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    platform.raise_once.add(K1)

    with pytest.raises(ConnectionError):
        await give_up("q", _failure())
    assert two.given_up == []
    assert await give_up("q", _failure()) == RunFailed(outcome={"given_up": "s", "status": "error"})
    assert platform.delivered == [({"run": "w", "got": {K1: {"failed": {"given_up": "s", "status": "error"}}}}, K1)]


async def test_at_the_bound_a_waiter_that_cannot_be_told_fails_under_its_own_key_where_it_was_released(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.index.detach([K2])
    await two.park("w", [K1], waiter=one.waiter(K2), under=K2)
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    platform.raise_once.add(K1)

    end = await give_up("q", _failure(abandoned=True))

    assert (one.given_up, two.given_up) == (["s"], ["w"])
    assert end == ResumeHandedOff()
    assert platform.delivered == [(RunFailed(outcome={"given_up": "w", "status": "error"}, run_delivery_id=K2), K1)]
    record = await one.index.read_resolution("s", "s")
    assert record is not None
    assert record.served == {K1}


async def test_at_the_bound_a_waiter_that_cannot_be_told_tells_its_own_waiter_which_ends(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("top", [K2])
    await two.park("w", [K1], waiter=one.waiter(K2), under=K2)
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    platform.raise_once.add(K1)

    end = await give_up("q", _failure(abandoned=True))

    assert end == ResumeHandedOff()
    assert platform.delivered == [({"run": "top", "got": {K2: {"failed": {"given_up": "w", "status": "error"}}}}, K2)]
    assert [key for key, _payload in platform.fired] == [K1, K2]


async def test_at_the_bound_a_waiter_that_never_parked_fails_under_its_key_and_nothing_is_ended(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)

    end = await give_up("q", _failure(abandoned=True))

    assert end == ResumeHandedOff()
    assert platform.delivered == [(RunFailed(outcome={"status": "error"}, run_delivery_id=K1), K1)]
    assert two.given_up == []
    assert platform.fired == []


async def test_a_waiter_bound_now_is_the_run_of_the_innermost_routing(platform: Platform, one: NeutralDriver) -> None:
    outer = set_chained_resume(one.waiter(K1).routing)
    bind = set_resume_continuation_tool("one_resume")
    inner = set_chained_resume(one.waiter(K2).routing)
    try:
        assert await bound_waiter(None) == Waiter(one.waiter(K2).routing)
    finally:
        reset_chained_resume(inner)
        reset_resume_continuation_tool(bind)
        reset_chained_resume(outer)
    assert await bound_waiter(None) is None
    assert platform.doors == {}


async def test_the_door_and_the_declaration_of_a_waiter_are_those_its_run_made_its_dispatch_under(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    held = CallerAskLanding(can_land=True, label="holder")
    later = datetime.now(UTC) + timedelta(hours=1)
    await one.park("s", ["q", "r"], deadline=later)
    with run_delivery(RunDelivery("answering", None)), declare_holder_caller_ask_landing(held):
        token = set_chained_resume(two.waiter(K1).routing)
        try:
            with run_delivery(RunDelivery("answered", None)), declare_holder_caller_ask_landing(None):
                await one.answer("q", "a")
        finally:
            reset_chained_resume(token)

    barrier = await one.index.read_barrier("s", "s")
    assert barrier is not None
    assert barrier.waiters == (Waiter(two.waiter(K1).routing, "answering", held),)
    door, until = platform.doors[K1]
    assert (door.run_delivery_id, door.identity, until) == ("answering", "alice", later)


@pytest.mark.usefixtures("platform")
async def test_a_step_nobody_waits_for_inline_is_driven_under_the_declaration_its_holder_stood_under(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    held, door = (CallerAskLanding(can_land=lands, label=str(lands)) for lands in (True, False))
    await one.park("s", ["q"], waiter=two.waiter(K1))
    unheld = await one.index.read_barrier("s", "s")
    await one.index.buffer("s", "s", "q", "a", waiter=dataclasses.replace(two.waiter(K2), holder_landing=held))
    barrier = await one.index.read_barrier("s", "s")
    assert unheld is not None
    assert barrier is not None

    with declare_caller_ask_landing(door):
        with held_landing(barrier):
            assert current_caller_ask_landing() == held
        with held_landing(unheld):
            assert current_caller_ask_landing() == door
        with _waiting_inline(None), held_landing(barrier):
            assert current_caller_ask_landing() == door


# --- kill -----------------------------------------------------------------------------------------


async def test_a_kill_ends_the_step_and_every_waiters_step_across_drivers(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("ww", [K2])
    await two.park("w", [K1], waiter=one.waiter(K2))
    await one.park("s", ["q"], waiter=two.waiter(K1))

    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    assert one.ended == [("s", "taken down"), ("ww", "taken down")]
    assert two.ended == [("w", "taken down")]
    for index, step in ((one.index, "s"), (two.index, "w"), (one.index, "ww")):
        record = await index.read_resolution(step, step)
        assert record is not None
        assert record.resolution == "aborted"
    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    assert len(one.ended) == 2


async def test_a_kill_tells_a_waiter_of_another_run_which_goes_on_and_ends_the_killed_runs_own(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("mine", [K1])
    await two.park("other", [K2])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2, run="run-other"))
    platform.raise_once.add(K2)

    with pytest.raises(ConnectionError):
        await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    assert platform.delivered == []
    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    assert (one.ended, two.ended) == ([("s", "taken down")], [("mine", "taken down")])
    failed = {"aborted": "s", "reason": "taken down"}
    assert platform.delivered == [({"run": "other", "got": {K2: {"failed": failed}}}, K2)]
    record = await one.index.read_resolution("s", "s")
    assert record is not None
    assert (record.resolution, record.served) == ("aborted", {K2})


async def test_an_abort_of_a_step_alone_tells_every_waiter_whatever_its_run(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("mine", [K1])
    await two.park("doorless", [K2])
    await one.park("s", ["q"], waiter=two.waiter(K1), under=K1)
    await one.index.buffer("s", "s", "q", "a", waiter=two.waiter(K2, run=None))

    await kill("q", "aborted", continuation_tool="one_resume", run_delivery_id=None)

    assert (one.ended, two.ended) == ([("s", "aborted")], [])
    assert [(end["run"], key) for end, key in platform.delivered] == [("mine", K1), ("doorless", K2)]


async def test_a_kill_whose_waiter_has_not_parked_raises_and_the_next_one_tells_it(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await one.park("s", ["q"], waiter=two.waiter(K1, run="run-other"))

    with pytest.raises(WaiterNotParkedError):
        await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    await two.park("other", [K1])
    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    assert one.ended == [("s", "taken down")]
    assert [key for _end, key in platform.delivered] == [K1]


async def test_a_kill_of_a_resolved_step_tells_a_waiter_of_another_run_its_recorded_end_and_drops_it(
    platform: Platform, one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("other", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1, run="run-other"))
    await end_of(one, "s")

    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    assert platform.delivered == [({"run": "other", "got": {K1: "done"}}, K1)]
    assert two.ended == []
    assert await one.index.read_resolution("s", "s") is None


async def test_a_kill_of_a_driven_step_raises_and_lands_after(one: NeutralDriver) -> None:
    await one.park("s", ["q"])
    async with one.index.claim("s", "s"):
        with pytest.raises(DriveInProgressError):
            await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    assert one.asked_to_abort == [("s", "taken down")]
    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    assert one.ended == [("s", "taken down")]


async def test_a_field_written_as_a_step_is_ended_from_outside_refuses_the_end(
    platform: Platform, one: NeutralDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    await one.park("s", ["q"])
    end_step = NeutralDriver.end_step

    async def write_then_end(self: NeutralDriver, lease: Any, barrier: Any, reason: str) -> RunFailed:
        await self.index.set_barrier_fields("s", "s", {"note": "new"})
        return await end_step(self, lease, barrier, reason)

    with monkeypatch.context() as patched:
        patched.setattr(NeutralDriver, "end_step", write_then_end)
        with pytest.raises(BarrierFieldsUnreadError):
            await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    assert (await one.index.read_resolution("s", "s")).resolution == "aborted"  # type: ignore[union-attr]


async def test_a_kill_of_a_resolved_step_kills_the_waiters_its_end_did_not_reach_and_drops_it(
    one: NeutralDriver, two: NeutralDriver
) -> None:
    await two.park("w", [K1])
    await one.park("s", ["q"], waiter=two.waiter(K1))
    await end_of(one, "s")

    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    assert two.ended == [("w", "taken down")]
    assert await one.index.read_resolution("s", "s") is None


async def test_a_kill_of_an_aborted_step_keeps_its_record(one: NeutralDriver) -> None:
    await one.park("s", ["q"])
    await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")

    await kill("q", "taken down again", continuation_tool="one_resume", run_delivery_id="run-door")

    record = await one.index.read_resolution("s", "s")
    assert record is not None
    assert record.resolution == "aborted"
    assert one.ended == [("s", "taken down")]


async def test_an_index_with_no_redis_holds_nothing_and_is_never_read(platform: Platform, one: NeutralDriver) -> None:
    from tai42_kit.clients.settings import RedisConnectionSettings
    from tai42_kit.interactions.park_index import ParkIndex

    platform.register(NeutralDriver(ParkIndex("probe:unreached", RedisConnectionSettings(redis_url=None)), "none"))
    await one.park("s", ["q"])

    assert await park_drivers.owner_of("q") is not None
    assert await park_drivers.owner_of("nobody") is None


async def test_a_kill_of_a_key_nobody_holds_raises_where_one_must_hold_it(one: NeutralDriver) -> None:
    with pytest.raises(ParkKillOwnerMissingError):
        await kill(K1, "taken down", continuation_tool=None, run_delivery_id="run-door")
    with pytest.raises(ParkKillOwnerMissingError):
        await kill("q", "taken down", continuation_tool="one_resume", run_delivery_id="run-door")
    await kill("q", "taken down", continuation_tool="another_resume", run_delivery_id="run-door")
    await one.index.detach([K2])
    await kill(K2, "taken down", continuation_tool=None, run_delivery_id="run-door")
