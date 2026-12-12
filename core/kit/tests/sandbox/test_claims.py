"""The claims: one shape for every hold, renewed while its work runs and lost loudly."""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Awaitable, Callable

import pytest
from tai42_contract.sandbox import SandboxError

from tai42_kit.sandbox.claims import ClaimExitUnansweredError, ClaimLostError, Hold, HoldKind, run_held, timeout_ms
from tai42_kit.time_testing import WAIT_TIMEOUT_S, in_virtual_time


def test_a_hold_round_trips_through_its_stored_value() -> None:
    hold = Hold(HoldKind.ACT, "tok")
    assert hold.encode() == "act|tok"
    assert Hold.decode("act|tok") == hold


@pytest.mark.parametrize("value", ["act", "act|", "owner|tok", "|tok"])
def test_a_stored_value_of_another_shape_is_a_corrupt_ledger(value: str) -> None:
    with pytest.raises(ValueError, match=r"sandbox ledger hold value|is not a valid HoldKind"):
        Hold.decode(value)


def test_a_timeout_in_milliseconds_is_at_least_one() -> None:
    assert (timeout_ms(0.0001), timeout_ms(1.5)) == (1, 1500)


class _Frame:
    """The frame's callbacks, each recording what it did in order."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.work_started = asyncio.Event()
        self.exit_started = asyncio.Event()
        self.may_die = asyncio.Event()

    async def renew(self) -> bool:
        return True

    async def lost(self) -> bool:
        return False

    async def done(self) -> str:
        self.work_started.set()
        return "done"

    async def fails(self) -> str:
        self.work_started.set()
        raise RuntimeError("the work failed")

    async def slow_to_die(self) -> str:
        self.work_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            self.log.append("work-dying")
            await asyncio.sleep(0.03)
            self.log.append("work-dead")
            raise
        raise AssertionError("the work was never cancelled")

    async def dies_once_let(self) -> str:
        self.work_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            self.log.append("work-dying")
            await self.may_die.wait()
            self.log.append("work-dead")
            raise
        raise AssertionError("the work was never cancelled")

    async def fails_as_it_dies(self) -> str:
        self.work_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            self.log.append("work-dying")
            raise SandboxError("the teardown failed") from None
        raise AssertionError("the work was never cancelled")

    async def release(self, result: str) -> bool:
        self.exit_started.set()
        self.log.append(f"release-start {result}")
        await asyncio.sleep(0.03)
        self.log.append("release-end")
        return True

    async def release_changed_nothing(self, _result: str) -> bool:
        self.exit_started.set()
        await asyncio.sleep(0.03)
        self.log.append("release-false")
        return False

    async def release_raises(self, _result: str) -> bool:
        self.exit_started.set()
        self.log.append("release-raises")
        await asyncio.sleep(0.03)
        try:
            raise KeyError("inner")
        except KeyError:
            raise ConnectionError("redis gone during the release") from None

    async def release_never_answers(self, _result: str) -> bool:
        self.exit_started.set()
        await asyncio.Event().wait()
        return True

    async def abort(self) -> None:
        self.exit_started.set()
        self.log.append("abort")

    async def abort_raises(self) -> None:
        self.exit_started.set()
        self.log.append("abort-start")
        await asyncio.sleep(0.03)
        raise ConnectionError("redis gone during the abort")

    async def discard(self, result: str) -> None:
        self.log.append(f"discard {result}")

    async def discard_raises(self, _result: str) -> None:
        self.log.append("discard-raises")
        raise RuntimeError("the discard failed")

    async def discard_never_answers(self, _result: str) -> None:
        self.log.append("discard-start")
        await asyncio.Event().wait()


def _held(
    frame: _Frame,
    work: Callable[[], Awaitable[str]],
    *,
    renew: Callable[[], Awaitable[bool]] | None = None,
    release: Callable[[str], Awaitable[bool]] | None = None,
    abort: Callable[[], Awaitable[object]] | None = None,
    discard: Callable[[str], Awaitable[None]] | None = None,
    timeout_seconds: float = 30,
) -> asyncio.Task[str]:
    return asyncio.create_task(
        run_held(
            work,
            renew=renew or frame.renew,
            release=release or frame.release,
            abort=abort or frame.abort,
            discard=discard,
            timeout_seconds=timeout_seconds,
            what="the act",
        )
    )


def _notes(error: BaseException) -> list[str]:
    return list(getattr(error, "__notes__", []))


@in_virtual_time
async def test_a_work_that_returns_is_released_while_its_claim_is_renewed() -> None:
    frame = _Frame()
    renewals = 0

    async def renew() -> bool:
        nonlocal renewals
        renewals += 1
        return True

    async def work() -> str:
        await asyncio.sleep(0.045)
        return "done"

    async def release(result: str) -> bool:
        frame.log.append(f"release {result}")
        return True

    assert (
        await asyncio.wait_for(_held(frame, work, renew=renew, release=release, timeout_seconds=0.03), WAIT_TIMEOUT_S)
        == "done"
    )
    # A renewal every third of the 0.03 s timeout: four land within the work's 0.045 s.
    assert renewals == 4
    assert frame.log == ["release done"]


async def test_a_work_that_raises_is_aborted_and_its_error_raised() -> None:
    frame = _Frame()

    with pytest.raises(RuntimeError, match=r"^the work failed$"):
        await asyncio.wait_for(_held(frame, frame.fails), WAIT_TIMEOUT_S)
    assert frame.log == ["abort"]


async def test_an_abort_that_raises_carries_the_work_s_error_as_its_context_not_its_cause() -> None:
    frame = _Frame()

    with pytest.raises(ConnectionError, match="redis gone during the abort") as raised:
        await asyncio.wait_for(_held(frame, frame.fails, abort=frame.abort_raises), WAIT_TIMEOUT_S)
    assert isinstance(raised.value.__context__, RuntimeError)
    assert raised.value.__cause__ is None


@pytest.mark.parametrize("answer", [False, RuntimeError("redis down")], ids=["lost", "unrenewable"])
async def test_a_lost_claim_cancels_the_work_awaits_its_end_then_aborts(answer: bool | BaseException) -> None:
    frame = _Frame()

    async def renew() -> bool:
        if isinstance(answer, BaseException):
            raise answer
        return answer

    with pytest.raises(ClaimLostError, match="the claim of the act was lost while its work ran"):
        await asyncio.wait_for(_held(frame, frame.slow_to_die, renew=renew, timeout_seconds=0.03), WAIT_TIMEOUT_S)
    assert frame.log == ["work-dying", "work-dead", "abort"]


@pytest.mark.parametrize(("discarded", "log"), [(True, ["release-false", "discard done"]), (False, ["release-false"])])
async def test_a_release_that_changed_nothing_discards_the_result_if_given_and_is_a_lost_claim(
    discarded: bool, log: list[str]
) -> None:
    frame = _Frame()

    with pytest.raises(ClaimLostError) as raised:
        await asyncio.wait_for(
            _held(
                frame, frame.done, release=frame.release_changed_nothing, discard=frame.discard if discarded else None
            ),
            WAIT_TIMEOUT_S,
        )
    assert str(raised.value) == "the hold of the act was lost before its release"
    assert _notes(raised.value) == []
    assert raised.value.__context__ is None
    assert frame.log == log


async def test_a_release_that_changed_nothing_whose_discard_raises_is_a_lost_claim_that_names_the_discard_s_error() -> (
    None
):
    frame = _Frame()

    with pytest.raises(ClaimLostError) as raised:
        await asyncio.wait_for(
            _held(frame, frame.done, release=frame.release_changed_nothing, discard=frame.discard_raises),
            WAIT_TIMEOUT_S,
        )
    assert str(raised.value) == (
        "the hold of the act was lost before its release; the discard of its result failed: "
        "RuntimeError('the discard failed')"
    )
    assert _notes(raised.value) == []
    assert isinstance(raised.value.__context__, RuntimeError)
    assert raised.value.__cause__ is None
    assert frame.log == ["release-false", "discard-raises"]


async def test_a_release_that_raises_is_the_exit_s_error_with_its_own_context_kept_and_no_abort() -> None:
    frame = _Frame()

    with pytest.raises(ConnectionError, match="redis gone during the release") as raised:
        await asyncio.wait_for(
            _held(frame, frame.done, release=frame.release_raises, discard=frame.discard), WAIT_TIMEOUT_S
        )
    assert isinstance(raised.value.__context__, KeyError)
    assert raised.value.__cause__ is None
    assert _notes(raised.value) == []
    assert frame.log == ["release-raises"]


async def test_a_cancel_during_a_release_that_raises_is_raised_with_the_release_s_error_noted() -> None:
    frame = _Frame()
    held = _held(frame, frame.done, release=frame.release_raises, discard=frame.discard)
    await asyncio.wait_for(frame.exit_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == ["release-raises"]
    assert _notes(raised.value) == [
        "the exit of the act failed under the cancellation: ConnectionError('redis gone during the release')"
    ]


@pytest.mark.parametrize("hops", range(1, 9))
async def test_a_cancel_landing_as_the_work_ends_is_raised_after_the_release_ran_to_its_end(hops: int) -> None:
    frame = _Frame()
    held = _held(frame, frame.done)
    for _ in range(hops):
        await asyncio.sleep(0)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == ["release-start done", "release-end"]
    assert _notes(raised.value) == []


async def test_cancels_during_the_release_neither_cut_it_nor_go_unraised() -> None:
    frame = _Frame()
    held = _held(frame, frame.done)
    await asyncio.wait_for(frame.exit_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()
    await asyncio.sleep(0.01)
    held.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == ["release-start done", "release-end"]


async def test_a_cancel_during_the_work_awaits_the_work_s_death_then_aborts() -> None:
    frame = _Frame()
    held = _held(frame, frame.slow_to_die)
    await asyncio.wait_for(frame.work_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()
    await asyncio.sleep(0.01)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == ["work-dying", "work-dead", "abort"]
    assert _notes(raised.value) == []


async def test_a_cancellation_of_the_work_whose_abort_raises_is_raised_with_the_abort_s_error_noted() -> None:
    frame = _Frame()
    held = _held(frame, frame.slow_to_die, abort=frame.abort_raises)
    await asyncio.wait_for(frame.work_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert _notes(raised.value) == [
        "the exit of the act failed under the cancellation: ConnectionError('redis gone during the abort')"
    ]


async def test_a_cancellation_during_an_abort_that_raises_is_raised_with_both_errors_noted() -> None:
    frame = _Frame()
    held = _held(frame, frame.fails, abort=frame.abort_raises)
    await asyncio.wait_for(frame.exit_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert _notes(raised.value) == [
        "the act had failed before its abort: RuntimeError('the work failed')",
        "the exit of the act failed under the cancellation: ConnectionError('redis gone during the abort')",
    ]


@pytest.mark.parametrize(("discarded", "log"), [(True, ["release-false", "discard done"]), (False, ["release-false"])])
async def test_a_cancel_during_a_release_that_changed_nothing_discards_if_given_and_notes_the_lost_hold(
    discarded: bool, log: list[str]
) -> None:
    frame = _Frame()
    held = _held(frame, frame.done, release=frame.release_changed_nothing, discard=frame.discard if discarded else None)
    await asyncio.wait_for(frame.exit_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == log
    assert _notes(raised.value) == [
        "the exit of the act failed under the cancellation: "
        "ClaimLostError('the hold of the act was lost before its release')"
    ]


async def test_a_cancel_during_a_release_whose_discard_raises_names_the_discard_s_error_on_the_lost_hold() -> None:
    frame = _Frame()
    held = _held(frame, frame.done, release=frame.release_changed_nothing, discard=frame.discard_raises)
    await asyncio.wait_for(frame.exit_started.wait(), WAIT_TIMEOUT_S)
    held.cancel()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == ["release-false", "discard-raises"]
    assert _notes(raised.value) == [
        "the exit of the act failed under the cancellation: "
        'ClaimLostError("the hold of the act was lost before its release; the discard of its result failed: '
        "RuntimeError('the discard failed')\")"
    ]


async def _logged(frame: _Frame, entry: str) -> None:
    """Return once ``frame`` has logged ``entry``; fail after ``WAIT_TIMEOUT_S``."""

    async def logged() -> None:
        while entry not in frame.log:
            await asyncio.sleep(0.001)

    await asyncio.wait_for(logged(), WAIT_TIMEOUT_S)


async def test_a_cancel_while_a_lost_claim_s_work_dies_is_raised_with_the_lost_claim_noted() -> None:
    frame = _Frame()
    held = _held(frame, frame.dies_once_let, renew=frame.lost, timeout_seconds=0.03)
    await _logged(frame, "work-dying")
    held.cancel()
    # Let die in the cancel's own step, so the work's death never races the deadline the cancel starts.
    frame.may_die.set()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert frame.log == ["work-dying", "work-dead", "abort"]
    assert _notes(raised.value) == [
        "the act had failed before its abort: ClaimLostError('the claim of the act was lost while its work ran')"
    ]


@in_virtual_time
async def test_an_exit_that_never_answers_ends_once_the_claim_s_timeout_passed() -> None:
    frame = _Frame()
    loop = asyncio.get_running_loop()
    started = loop.time()

    with pytest.raises(
        ClaimExitUnansweredError,
        match=r"^the exit of the act did not end within its claim's timeout; what it wrote is not known$",
    ):
        await asyncio.wait_for(
            _held(frame, frame.done, release=frame.release_never_answers, timeout_seconds=0.2), WAIT_TIMEOUT_S
        )
    assert loop.time() - started == pytest.approx(0.2)


@in_virtual_time
async def test_an_exit_that_never_answers_under_cancels_ends_once_the_timeout_passed_the_lost_hold_noted() -> None:
    frame = _Frame()
    loop = asyncio.get_running_loop()
    started = loop.time()
    held = _held(frame, frame.done, release=frame.release_never_answers, timeout_seconds=0.2)
    await asyncio.wait_for(frame.exit_started.wait(), WAIT_TIMEOUT_S)
    for _ in range(3):
        held.cancel()
        await asyncio.sleep(0.02)

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert loop.time() - started == pytest.approx(0.2)
    [note] = _notes(raised.value)
    assert note == (
        'the exit of the act failed under the cancellation: ClaimExitUnansweredError("the exit of the act did not '
        "end within its claim's timeout; what it wrote is not known\")"
    )


@in_virtual_time
async def test_a_discard_that_never_answers_ends_once_the_claim_s_timeout_passed() -> None:
    frame = _Frame()
    loop = asyncio.get_running_loop()
    started = loop.time()
    held = _held(
        frame,
        frame.done,
        release=frame.release_changed_nothing,
        discard=frame.discard_never_answers,
        timeout_seconds=0.2,
    )

    with pytest.raises(
        ClaimExitUnansweredError,
        match=r"^the exit of the act did not end within its claim's timeout; what it wrote is not known$",
    ):
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert loop.time() - started == pytest.approx(0.2)
    assert frame.log == ["release-false", "discard-start"]


@in_virtual_time
async def test_a_discard_that_never_answers_under_cancels_ends_once_the_timeout_passed_the_unknown_exit_noted() -> None:
    frame = _Frame()
    loop = asyncio.get_running_loop()
    started = loop.time()
    held = _held(
        frame,
        frame.done,
        release=frame.release_changed_nothing,
        discard=frame.discard_never_answers,
        timeout_seconds=0.2,
    )
    await _logged(frame, "discard-start")
    for _ in range(3):
        held.cancel()
        await asyncio.sleep(0.02)

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert loop.time() - started == pytest.approx(0.2)
    assert _notes(raised.value) == [
        'the exit of the act failed under the cancellation: ClaimExitUnansweredError("the exit of the act did not '
        "end within its claim's timeout; what it wrote is not known\")"
    ]


async def test_a_lost_claim_whose_work_fails_as_it_stops_raises_the_lost_claim_naming_that_error() -> None:
    frame = _Frame()

    with pytest.raises(ClaimLostError) as raised:
        await asyncio.wait_for(
            _held(frame, frame.fails_as_it_dies, renew=frame.lost, timeout_seconds=0.03), WAIT_TIMEOUT_S
        )
    assert str(raised.value) == (
        "the claim of the act was lost while its work ran; the work then failed as it stopped: "
        "SandboxError('the teardown failed')"
    )
    assert isinstance(raised.value.__context__, SandboxError)
    assert raised.value.__cause__ is None
    assert "the teardown failed" in "".join(traceback.format_exception(raised.value))
    assert frame.log == ["work-dying", "abort"]


@in_virtual_time
async def test_a_cancel_while_a_lost_claim_s_work_fails_as_it_stops_notes_that_error() -> None:
    frame = _Frame()
    exit_held = asyncio.Event()

    async def abort() -> None:
        frame.log.append("abort")
        await exit_held.wait()

    held = _held(frame, frame.fails_as_it_dies, renew=frame.lost, abort=abort, timeout_seconds=0.03)
    await _logged(frame, "abort")
    held.cancel()
    exit_held.set()

    with pytest.raises(asyncio.CancelledError) as raised:
        await asyncio.wait_for(held, WAIT_TIMEOUT_S)
    assert _notes(raised.value) == [
        'the act had failed before its abort: ClaimLostError("the claim of the act was lost while its work ran; '
        "the work then failed as it stopped: SandboxError('the teardown failed')\")"
    ]
