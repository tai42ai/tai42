"""The work engaged with the reload gate, as a retiring generation sees it.

A request or a tool-run supervisor that drives or waits on the reload gate cannot finish
before the gate is released, so a retire neither counts it against the drain budget nor
severs it. These cases cover the shapes that reach the gate from somewhere other than the
request's or the supervisor's own task: a supervised run whose tool call runs in a child
task, a request that starts waiting after the retire began, two calls sharing one
request record, and a call of an SSE session (its own request, running under the session's
stream) that drives a reload.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Callable
from typing import Any

import pytest
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached
from tests._fakes.rebuild import empty_manifest, no_rebuild

from tai42_skeleton.app.admission import (
    admit_session_call,
    mark_current_request_drain_exempt,
    track_current_stream_replies,
)
from tai42_skeleton.app.epoch import Epoch, current_epoch
from tai42_skeleton.app.epoch_build import build_and_swap_epoch
from tai42_skeleton.app.reload_gate import reload_gate
from tai42_skeleton.config.deployment_env import DeploymentOwnership

from ._admitted_request import served_request
from ._boot_generation import ClosingSupervisor, epoch_state_reset, install_boot, serve_sentinel
from ._deferred_retire_tail import deferred_tails_finished
from ._drain_report import DRAIN_ERROR
from ._session_stream_reply import reply_event

pytestmark = pytest.mark.usefixtures(epoch_state_reset.__name__)


async def test_a_supervised_run_whose_tool_call_runs_in_a_child_task_survives_its_own_retire() -> None:
    """A background tool run whose tool call runs in a child task (the run gathers it): the call
    that drives a reload is still the run's work, so the retire it drives leaves the run running
    and it records its real outcome."""
    from tai42_skeleton.operations.tool_runs.in_flight import _discard_supervisor, _enroll_supervisor

    install_boot("boot-app")
    boot = current_epoch()
    outcome: list[str] = []

    async def _tool_call() -> None:
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=0.5,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        await asyncio.sleep(0)  # the reload's fleet wait runs after the swap
        outcome.append("tool call completed")

    async def _background_run() -> None:
        await asyncio.gather(_tool_call())
        outcome.append("run completed")

    task = asyncio.create_task(_background_run())
    _enroll_supervisor(task, boot.number)
    task.add_done_callback(_discard_supervisor)
    try:
        await task
    except asyncio.CancelledError as exc:
        outcome.append(f"cancelled: {exc}")
    assert outcome == ["tool call completed", "run completed"]
    await deferred_tails_finished()
    assert not boot.driving_tasks


async def test_a_task_outliving_its_supervisor_drives_nothing() -> None:
    """A task that copied a supervised run's context and outlived the run acts for no run."""
    from tai42_skeleton.operations.tool_runs.in_flight import (
        _discard_supervisor,
        _enroll_supervisor,
        running_supervisor,
    )

    install_boot("boot-app")
    boot = current_epoch()
    spawned: list[asyncio.Task[None]] = []
    go = asyncio.Event()

    async def _later() -> None:
        await park_until(go)
        async with reload_gate.driving():
            pass

    async def _run() -> None:
        spawned.append(asyncio.create_task(_later()))

    task = asyncio.create_task(_run())
    _enroll_supervisor(task, boot.number)
    task.add_done_callback(_discard_supervisor)
    await task
    assert running_supervisor() is None
    go.set()
    await spawned[0]
    assert boot.driving_tasks == set()
    assert not boot.waiting_tasks


async def test_a_request_waiting_on_the_gate_leaves_the_in_flight_count_while_it_waits() -> None:
    """While a request waits on the gate it cannot move, so it is not counted; once it holds
    the gate without driving it is ordinary in-flight work again."""
    install_boot("boot-app")
    boot = current_epoch()
    acquired = asyncio.Event()
    release = asyncio.Event()

    async def _lookup() -> None:
        async with reload_gate.synchronized():
            acquired.set()
            await park_until(release)

    async with reload_gate.synchronized():
        request = served_request(boot, _lookup)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while not boot.waiting:
                await asyncio.sleep(0)
        assert boot.in_flight == 0
    await wait_reached(acquired, "the lookup's acquire")
    assert boot.in_flight == 1
    assert not boot.waiting
    release.set()
    await request
    assert boot.in_flight == 0


async def test_a_request_reaching_the_gate_during_a_synchronous_drain_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bus-delivered reload (no driver) drains synchronously; a request of the retiring
    generation that starts waiting on the gate meanwhile is not waited for and not reported:
    the retire defers, and the request is never severed while it waits."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    go = asyncio.Event()

    async def _lookup() -> None:
        await park_until(go)
        async with reload_gate.synchronized():
            log.append("waited out")
        log.append("answered")

    request = served_request(boot, _lookup)
    await asyncio.sleep(0)
    _drain_entries(monkeypatch, lambda _entry: go.set())  # the request reaches the gate as the drain waits
    with caplog.at_level(logging.ERROR):
        async with reload_gate.synchronized():  # the bus-delivered reload holds the gate
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=WAIT_TIMEOUT_S,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
            assert log == [], "the retire closed under a request waiting on the gate"
        await request
        await deferred_tails_finished()
    assert log == ["waited out", "answered", "closed"]
    # A drain that waited on the request blocked on the gate runs out its deadline and reports it.
    assert DRAIN_ERROR not in caplog.text


@pytest.mark.parametrize("gives_up", ["at-once", "during-the-supervisor-drain"])
async def test_a_gate_waiter_giving_up_after_the_synchronous_drain_ended_leaves_no_request_severed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gives_up: str
) -> None:
    """A bus-delivered reload (no driver) drains synchronously; a request of the retiring
    generation starts waiting on the gate (the synchronous drain stops waiting) and then gives
    up before the retire reads the generation again. The ordinary request still in flight is
    drained before the transports close, within the budget, and nothing is reported."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    go = asyncio.Event()
    leave = asyncio.Event()

    async def _ordinary() -> None:
        await park_until(leave)
        log.append("answered")

    async def _lookup() -> None:
        await park_until(go)
        async with reload_gate.synchronized():
            log.append("waiter acquired")

    ordinary = served_request(boot, _ordinary)
    waiter = served_request(boot, _lookup)
    await asyncio.sleep(0)
    loop = asyncio.get_running_loop()

    if gives_up == "during-the-supervisor-drain":
        from tai42_skeleton.operations.tool_runs import supervisor

        drain_supervisors = supervisor.drain_supervisors

        async def _waiter_leaves_then_drain(*args: object, **kwargs: object) -> None:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            await drain_supervisors(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(supervisor, "drain_supervisors", _waiter_leaves_then_drain)

    def _waiter_arrives_then_leaves() -> None:
        go.set()
        if gives_up == "at-once":
            loop.call_soon(waiter.cancel)

    def _at_drain(entry: int) -> None:
        if entry == 1:
            _waiter_arrives_then_leaves()  # as the synchronous drain waits
        else:
            leave.set()  # as the drain of the ordinary request resumes

    _drain_entries(monkeypatch, _at_drain)
    with caplog.at_level(logging.ERROR):
        async with reload_gate.synchronized():  # the bus-delivered reload holds the gate
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=WAIT_TIMEOUT_S,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        await asyncio.wait_for(asyncio.gather(ordinary, waiter, return_exceptions=True), WAIT_TIMEOUT_S)
        await deferred_tails_finished()
    assert log == ["answered", "closed"], f"the retire closed under an in-flight request: {log}"
    assert boot.in_flight == 0
    assert DRAIN_ERROR not in caplog.text


def _drain_entries(monkeypatch: pytest.MonkeyPatch, on_entry: Callable[[int], None]) -> None:
    """Call ``on_entry(n)`` as the ``n``-th drain of a generation's admitted work enters its wait."""
    drain = Epoch._drain_in_flight
    entries = itertools.count(1)

    async def entered(self: Epoch, deadline: float, *, until_gate_wait: bool = False) -> bool:
        on_entry(next(entries))
        return await drain(self, deadline, until_gate_wait=until_gate_wait)

    monkeypatch.setattr(Epoch, "_drain_in_flight", entered)


def _tail_waits(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the name of each wait the retire tail of an epoch enters, as it enters it."""
    entered: list[str] = []
    for name in ("_wait_driving", "_wait_gate_waiters"):
        wait = getattr(Epoch, name)

        async def recorded(self: Epoch, *, _name: str = name, _wait: Any = wait) -> None:
            entered.append(_name)
            await _wait(self)

        monkeypatch.setattr(Epoch, name, recorded)
    return entered


async def test_a_request_waiting_on_the_gate_after_the_tail_turned_over_is_never_severed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retire's tail has let the gate turn over and waits for its driver; another reload
    then holds the gate and a request of the retiring generation starts waiting on it. The
    tail closes the transports only after that request has acquired the gate and answered."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    driver_answers = asyncio.Event()
    other_holds = asyncio.Event()
    release_other = asyncio.Event()

    async def _driver() -> None:
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=0.05,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
        await park_until(driver_answers)
        log.append("driver answered")

    async def _other_reload() -> None:
        async with reload_gate.synchronized():
            other_holds.set()
            await park_until(release_other)

    async def _late_lookup() -> None:
        await park_until(other_holds)
        async with reload_gate.synchronized():
            log.append("late waiter acquired")
        log.append("late waiter answered")

    tail_waits = _tail_waits(monkeypatch)
    driver = served_request(boot, _driver)
    # Swapped; the tail turned the gate over, drained, and waits for the driver.
    await poll_until(lambda: tail_waits == ["_wait_driving"])
    late = served_request(boot, _late_lookup)
    other = asyncio.create_task(_other_reload())
    await wait_reached(other_holds, "the other reload's hold")
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.waiting:
            await asyncio.sleep(0)
    driver_answers.set()
    await driver
    # The driver has answered; the tail now waits for the request waiting on the gate.
    await poll_until(lambda: tail_waits[-1:] == ["_wait_gate_waiters"])
    assert log == ["driver answered"], f"the tail closed under a request waiting on the gate: {log}"
    release_other.set()
    await other
    await late
    await deferred_tails_finished()
    assert log == ["driver answered", "late waiter acquired", "late waiter answered", "closed"]


async def test_two_calls_sharing_one_request_record_wait_on_the_gate_independently() -> None:
    """Two tasks acting for one request (child tasks copy its record) wait on the gate
    together; one giving up leaves the other recorded as waiting."""
    install_boot("boot-app")
    boot = current_epoch()
    waiters: list[asyncio.Task[None]] = []
    finish = asyncio.Event()

    async def _waiter() -> None:
        async with reload_gate.synchronized():
            pass

    async def _session() -> None:
        waiters.extend(asyncio.create_task(_waiter()) for _ in range(2))
        await park_until(finish)

    async with reload_gate.synchronized():
        request = served_request(boot, _session)
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            while len(waiters) < 2:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert boot.waiting
        waiters[0].cancel()
        await asyncio.gather(waiters[0], return_exceptions=True)
        assert boot.waiting, "one call giving up dropped the other's wait"
    await waiters[1]
    assert not boot.waiting
    finish.set()
    await request
    assert boot.in_flight == 0


async def test_a_session_call_driving_a_reload_answers_before_the_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reload driven by a call of an SSE session (the call runs in its own task under the
    session stream, which exempted itself from the drain) defers the retire, so the reload
    answers at once; the call is its own request, so the close, which ends the session,
    waits until the call has answered and its reply is written."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    swapped = asyncio.Event()
    answer = asyncio.Event()

    async def _session_call() -> None:
        admit_session_call(1)
        async with reload_gate.driving():
            await build_and_swap_epoch(
                {},
                rebuild=no_rebuild,
                build_serving_app=serve_sentinel("new-app"),
                drain_deadline=WAIT_TIMEOUT_S,
                ownership=DeploymentOwnership(),
                read_manifest=empty_manifest,
            )
            swapped.set()
        await park_until(answer)
        log.append("driver answered")

    async def _session_stream() -> None:
        mark_current_request_drain_exempt()
        replies = track_current_stream_replies()
        assert replies is not None
        await asyncio.create_task(_session_call())
        replies.wrote(reply_event(1))

    with caplog.at_level(logging.ERROR):
        stream = served_request(boot, _session_stream)
        await asyncio.wait_for(swapped.wait(), WAIT_TIMEOUT_S)
        await asyncio.sleep(0.1)
        assert log == [], "the close ran before the session's driver answered"
        answer.set()
        await stream
        await deferred_tails_finished()
    assert log == ["driver answered", "closed"]
    assert (boot.driving, boot.in_flight) == (set(), 0)
    # A reload that drained inside its own driver waits on that driver's request to its deadline and reports it.
    assert DRAIN_ERROR not in caplog.text


async def test_a_session_call_driving_a_body_that_does_not_swap_drives_nothing_once_it_answered() -> None:
    """A call of an SSE session drives a gated body that keeps the generation (an MCP
    re-probe); once the call answered, the open session leaves nothing driving."""
    install_boot("boot-app")
    boot = current_epoch()
    hold = asyncio.Event()
    seen: dict[str, object] = {}

    async def _session_call() -> None:
        admit_session_call(1)
        async with reload_gate.driving():
            seen["driving"] = len(boot.driving)

    async def _session_stream() -> None:
        mark_current_request_drain_exempt()
        replies = track_current_stream_replies()
        assert replies is not None
        await asyncio.create_task(_session_call())
        await asyncio.sleep(0)
        replies.wrote(reply_event(1))
        seen["after"] = (boot.engaged, boot.in_flight)
        await park_until(hold)

    stream = served_request(boot, _session_stream)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while "after" not in seen:
            await asyncio.sleep(0)
    hold.set()
    await stream
    assert seen == {"driving": 1, "after": (False, 0)}
