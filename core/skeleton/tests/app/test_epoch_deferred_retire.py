"""The deferred retire tail of an engaged generation: what it drains once the recorded waits end, and how it fails.

An engaged generation's retire hands its drain and its close to a background tail. Work that
waited on a recorded lock is left alone while it waits; once the wait ends it is ordinary work
and the tail drains it like the synchronous retire does, the tool-run supervisors included. A
retire that has seen the generation engaged hands it to the tail even when that work stops
waiting before the retire returns, so the work a synchronous drain left out is still drained. A
failure of the tail itself is logged at ERROR with its traceback. A replaced monitoring backend
is shut down once the last run that writes to it has ended, off the serving loop, on both paths.
"""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.monitoring import SpanKind
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, park_until_blocking, poll_until

from tai42_skeleton.app import epoch_retire as epoch_retire_mod
from tai42_skeleton.app import instance
from tai42_skeleton.app.admission import mark_current_request_drain_exempt
from tai42_skeleton.app.epoch import Epoch, current_epoch
from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.monitoring import NoOpMonitoring, get_monitoring, init_monitoring

from .._fakes.otel_monitoring import OtelSpanCapture
from ._admitted_request import served_request
from ._boot_generation import ClosingSupervisor, epoch_state_reset, install_boot
from ._supervised_retire import RETIRE_REASON, bus_delivered_reload, supervised

pytestmark = pytest.mark.usefixtures(epoch_state_reset.__name__)


async def _until_cancelled(log: list[str], name: str) -> None:
    """A run's remaining work, which never finishes on its own: logs the cancel that ends it."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError as exc:
        log.append(f"{name} cancelled: {exc}")
        raise


@pytest.mark.usefixtures("process_app_bound")
async def test_a_supervised_run_leaving_its_recorded_wait_is_drained_by_the_deferred_tail() -> None:
    """A background run of the retiring generation waits on fleet work while the reload retires it,
    so the retire neither drains nor cancels it. Once the wait ends, the run is ordinary work of
    that generation: the deferred tail drains it within the budget, cancelling it with the retire's
    reason, before it closes the transports."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    job_done = asyncio.Event()

    async def _supervised_run() -> None:
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            await park_until(job_done)
        log.append("left the wait")
        await _until_cancelled(log, "run")

    run = supervised(_supervised_run)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.waiting_tasks:
            await asyncio.sleep(0)
    await bus_delivered_reload(drain_deadline=0.05)
    [tail] = epoch_retire_mod.deferred_retires()
    assert log == [], "the retire drained or closed under a run in a recorded wait"
    job_done.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await tail
    assert run.done(), "the deferred tail closed the generation and left its run running"
    assert log == [
        "left the wait",
        f"run cancelled: {RETIRE_REASON}",
        "closed",
    ]


@pytest.mark.usefixtures("process_app_bound")
async def test_a_failing_deferred_tail_is_logged_at_error_with_its_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The deferred tail runs in the background with nobody awaiting it, so its own failure is
    logged at ERROR, naming the task, with the exception's traceback."""
    install_boot("boot-app")
    boot = current_epoch()
    boot.supervisor = ClosingSupervisor([])  # type: ignore[assignment]
    job_done = asyncio.Event()

    def _failing_certification(old: Epoch, retired: int) -> None:
        raise RuntimeError("certification exploded")

    monkeypatch.setattr(epoch_retire_mod, "arm_retired_generation_certification", _failing_certification)

    async def _waiter() -> None:
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            await park_until(job_done)

    request = served_request(boot, _waiter)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.waiting:
            await asyncio.sleep(0)
    with caplog.at_level(logging.ERROR, logger=epoch_retire_mod.__name__):
        await bus_delivered_reload(drain_deadline=0.05)
        [tail] = epoch_retire_mod.deferred_retires()
        job_done.set()
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await request
            with pytest.raises(RuntimeError, match="certification exploded"):
                await tail
        await asyncio.sleep(0)  # the done-callbacks run on the loop's next turn
    [record] = [r for r in caplog.records if r.name == epoch_retire_mod.__name__ and r.levelno == logging.ERROR]
    assert f"tai-epoch-{boot.number}-deferred-retire" in record.getMessage()
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], RuntimeError)


@pytest.mark.usefixtures("process_app_bound")
async def test_a_wait_that_ends_during_the_run_drain_leaves_the_retire_to_the_tail() -> None:
    """The generation is engaged when the retire starts: a background run waits on fleet work, so
    the synchronous drain of the admitted work is skipped and the run is kept out of the run drain.
    That wait ends while the run drain is cancelling another run. The retire still hands the drain
    and the close to the tail: the admitted request in flight is drained within the budget and the
    run that waited is drained, before the transports close."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    job_done = asyncio.Event()

    async def _waiting_run() -> None:
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            await park_until(job_done)
        log.append("left the wait")
        await _until_cancelled(log, "waiting run")

    async def _ordinary_run() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            job_done.set()  # the fleet work the other run waits on ends during the run drain
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                while boot.waiting_tasks:
                    await asyncio.sleep(0)
            log.append("ordinary run cancelled")
            raise

    request_released = asyncio.Event()

    async def _request() -> None:
        await park_until(request_released)  # still in flight once the retire has handed over to the tail
        log.append("request answered")

    waiting_run = supervised(_waiting_run)
    ordinary_run = supervised(_ordinary_run)
    request = served_request(boot, _request)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.waiting_tasks or not boot.in_flight:
            await asyncio.sleep(0)
    await bus_delivered_reload(drain_deadline=1.0)
    assert "closed" not in log, f"the retire closed under the generation's undrained work: {log}"
    [tail] = epoch_retire_mod.deferred_retires()
    request_released.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await tail
    await request
    assert waiting_run.done(), "the retire closed the generation and left the run that waited running"
    assert ordinary_run.done()
    assert log == [
        "left the wait",
        "ordinary run cancelled",
        "request answered",
        f"waiting run cancelled: {RETIRE_REASON}",
        "closed",
    ]


@pytest.mark.usefixtures("process_app_bound")
async def test_a_request_that_starts_waiting_during_the_run_drain_leaves_the_retire_to_the_tail() -> None:
    """The generation is not engaged when the retire starts. An admitted request outlives the
    drain budget of the synchronous admitted drain, then starts a recorded wait on fleet work while
    the run drain cancels a background run, and is still waiting once that drain has ended. The
    retire hands the generation to the tail instead of closing it under the waiting request: the
    tail closes the transports only after the request has left its wait and answered."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    run_drain_started = asyncio.Event()
    job_done = asyncio.Event()

    async def _ordinary_run() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            run_drain_started.set()  # the request starts its wait during the run drain
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                while not boot.waiting:
                    await asyncio.sleep(0)
            log.append("ordinary run cancelled")
            raise

    async def _request() -> None:
        await park_until(run_drain_started)
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            await park_until(job_done)
        log.append("request answered")

    ordinary_run = supervised(_ordinary_run)
    request = served_request(boot, _request)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.in_flight:
            await asyncio.sleep(0)
    await bus_delivered_reload(drain_deadline=0.05)
    assert boot.waiting, "the request left its recorded wait before the retire returned"
    assert "closed" not in log, f"the retire closed the generation under a request in a recorded wait: {log}"
    [tail] = epoch_retire_mod.deferred_retires()
    job_done.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await tail
        await request
    assert ordinary_run.done()
    assert log == [
        "ordinary run cancelled",
        "request answered",
        "closed",
    ]


async def test_a_run_kept_out_of_the_run_drain_while_waiting_is_drained_before_the_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The generation is not engaged when the retire starts. While the synchronous drain waits on
    an admitted request, the test records a wait of a background run of the generation on the
    epoch's wait state directly (``Epoch.begin_task_wait``), so the run drain keeps that run out.
    The real recorders cannot start such a wait after the swap: they record a background run only
    while its generation is live (see the ``epoch_retire`` module docstring). The wait ends while
    the run drain cancels another run. The run that was kept out is still drained before the
    transports close, as is the admitted request."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    waiting_run = supervised(lambda: _until_cancelled(log, "waiting run"))

    async def _ordinary_run() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            boot.end_task_wait(waiting_run)  # the kept-out run's wait ends during the run drain
            log.append("ordinary run cancelled")
            raise

    request_released = asyncio.Event()

    async def _request() -> None:
        await park_until(request_released)  # still in flight once the retire has handed over to the tail
        log.append("request answered")

    ordinary_run = supervised(_ordinary_run)
    drain = boot._drain_in_flight

    wait_started = False

    async def _drain_while_a_run_starts_waiting(deadline: float, **kwargs: bool) -> bool:
        nonlocal wait_started
        if not wait_started:
            wait_started = True
            asyncio.get_running_loop().call_soon(boot.begin_task_wait, waiting_run)
        return await drain(deadline, **kwargs)

    monkeypatch.setattr(boot, "_drain_in_flight", _drain_while_a_run_starts_waiting)
    request = served_request(boot, _request)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.in_flight:
            await asyncio.sleep(0)
    await bus_delivered_reload(drain_deadline=1.0)
    [tail] = epoch_retire_mod.deferred_retires()
    request_released.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await tail
    await request
    assert waiting_run.done(), "the retire closed the generation and left the run that waited running"
    assert ordinary_run.done()
    assert log == [
        "ordinary run cancelled",
        "request answered",
        f"waiting run cancelled: {RETIRE_REASON}",
        "closed",
    ]


@pytest.mark.usefixtures("process_app_bound")
async def test_a_call_whose_wait_ends_while_a_driver_still_runs_is_answered_before_the_close() -> None:
    """A call waits on fleet work while a run drives the gate, so the retire leaves both to the tail.
    The call's wait ends while the tail waits for the driver. The call is then ordinary work again:
    the tail drains it before it closes the transports."""
    install_boot("boot-app")
    boot = current_epoch()
    log: list[str] = []
    boot.supervisor = ClosingSupervisor(log)  # type: ignore[assignment]
    job_done = asyncio.Event()
    driver_done = asyncio.Event()
    reply_written = asyncio.Event()

    async def _call() -> None:
        async with tai42_app.lifecycle.waiting_on_fleet_work():
            await park_until(job_done)
        await park_until(reply_written)
        log.append("call answered")

    call = served_request(boot, _call)
    driver = asyncio.create_task(park_until(driver_done))
    boot.driving_tasks.add(driver)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while not boot.waiting:
            await asyncio.sleep(0)
    await bus_delivered_reload(drain_deadline=WAIT_TIMEOUT_S)
    [tail] = epoch_retire_mod.deferred_retires()
    for _ in range(20):  # the tail reaches its wait for the driver
        await asyncio.sleep(0)
    job_done.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while boot.waiting:
            await asyncio.sleep(0)
    driver_done.set()
    await driver
    for _ in range(20):  # the tail goes on once the driver ended
        await asyncio.sleep(0)
    assert log == [], "the tail closed the generation under a call that had not answered"
    reply_written.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await tail
    await call
    assert log == ["call answered", "closed"]


@pytest.mark.usefixtures("process_app_bound")
@pytest.mark.parametrize(
    ("door", "waits"),
    # The retire cancels a background run that does not wait, so only one that waits outlives the swap.
    [("request", False), ("request", True), ("job", False), ("job", True), ("background-run", True)],
)
async def test_a_run_in_progress_over_a_reload_writes_its_trace_to_the_replaced_backend(
    otel_monitoring: OtelSpanCapture, monkeypatch: pytest.MonkeyPatch, door: str, waits: bool
) -> None:
    install_boot("boot-app")
    boot = current_epoch()
    boot.supervisor = ClosingSupervisor([])  # type: ignore[assignment]
    released = asyncio.Event()
    started = asyncio.Event()
    shut_down = threading.Event()
    shutdown = otel_monitoring.writer.shutdown

    def _shutdown() -> None:
        shutdown()
        shut_down.set()

    monkeypatch.setattr(otel_monitoring.writer, "shutdown", _shutdown)
    monkeypatch.setattr(instance, "bound_serving_loop", asyncio.get_running_loop)

    async def _run() -> None:
        with get_monitoring().writer.start_span(name="run", kind=SpanKind.CHAIN):
            started.set()
            if waits:
                async with tai42_app.lifecycle.waiting_on_fleet_work():
                    await park_until(released)
            else:
                await park_until(released)
            with get_monitoring().writer.start_span(name="call after the reload", kind=SpanKind.TOOL):
                pass

    async def _job() -> None:
        with tai42_app.lifecycle.admitted_job():
            await _run()

    if door == "request":
        run = served_request(boot, _run)
    else:
        run = asyncio.create_task(_job()) if door == "job" else supervised(_run)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await started.wait()
        while waits and not (boot.waiting or boot.waiting_tasks):
            await asyncio.sleep(0)
    reload = asyncio.create_task(bus_delivered_reload(drain_deadline=WAIT_TIMEOUT_S))
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        while current_epoch() is boot:
            await asyncio.sleep(0)
    assert isinstance(get_monitoring(), NoOpMonitoring)
    assert not shut_down.is_set()
    released.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await reload
        await run
        await asyncio.gather(*epoch_retire_mod.deferred_retires())
    assert await asyncio.to_thread(shut_down.wait, WAIT_TIMEOUT_S)
    assert [span.name for span in otel_monitoring.exporter.get_finished_spans()] == ["call after the reload", "run"]


@pytest.mark.usefixtures("process_app_bound")
async def test_a_root_of_a_retired_generation_writes_its_whole_trace_to_the_replaced_backend(
    otel_monitoring: OtelSpanCapture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn or a hook run is no work the generation counts, so the retire ends while it goes on."""
    install_boot("boot-app")
    current_epoch().supervisor = ClosingSupervisor([])  # type: ignore[assignment]
    released = asyncio.Event()
    started = asyncio.Event()
    shut_down = threading.Event()
    shutdown = otel_monitoring.writer.shutdown

    def _shutdown() -> None:
        shutdown()
        shut_down.set()

    monkeypatch.setattr(otel_monitoring.writer, "shutdown", _shutdown)

    async def _run() -> None:
        with get_monitoring().writer.start_span(name="run", kind=SpanKind.CHAIN):
            started.set()
            await park_until(released)
            with get_monitoring().writer.start_span(name="call after the reload", kind=SpanKind.TOOL):
                pass

    run = spawn_root_task(_run())
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await started.wait()
        await bus_delivered_reload(drain_deadline=WAIT_TIMEOUT_S)
    assert isinstance(get_monitoring(), NoOpMonitoring)
    assert not shut_down.is_set()
    released.set()
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await run
    assert await asyncio.to_thread(shut_down.wait, WAIT_TIMEOUT_S)
    assert [span.name for span in otel_monitoring.exporter.get_finished_spans()] == ["call after the reload", "run"]


@pytest.mark.usefixtures("process_app_bound", "monitoring_registry_cleared")
async def test_a_long_lived_stream_keeps_no_replaced_backend_running() -> None:
    install_boot("boot-app")
    current_epoch().supervisor = ClosingSupervisor([])  # type: ignore[assignment]
    closed = asyncio.Event()
    opened = asyncio.Event()
    shut_down = threading.Event()
    backend = NoOpMonitoring()
    backend.writer.shutdown = shut_down.set  # type: ignore[method-assign]
    init_monitoring(backend)

    async def _stream() -> None:
        mark_current_request_drain_exempt()
        opened.set()
        await park_until(closed)

    stream = served_request(current_epoch(), _stream)
    async with asyncio.timeout(WAIT_TIMEOUT_S):
        await opened.wait()
        await bus_delivered_reload(drain_deadline=WAIT_TIMEOUT_S)
    assert await asyncio.to_thread(shut_down.wait, WAIT_TIMEOUT_S)
    assert not stream.done()
    closed.set()
    await stream


@pytest.mark.usefixtures("process_app_bound", "monitoring_registry_cleared")
async def test_a_replaced_backend_whose_collector_hangs_holds_up_no_reload() -> None:
    install_boot("boot-app")
    current_epoch().supervisor = ClosingSupervisor([])  # type: ignore[assignment]
    hanging = threading.Event()
    collector_back = threading.Event()
    backend = NoOpMonitoring()
    serving_thread = threading.current_thread()
    shut_down_on: list[threading.Thread] = []

    def _hang() -> None:
        shut_down_on.append(threading.current_thread())
        hanging.set()
        # A shutdown on the serving loop fails the test below instead of stopping the loop.
        if shut_down_on[0] is not serving_thread:
            park_until_blocking(collector_back)

    backend.writer.shutdown = _hang  # type: ignore[method-assign]
    init_monitoring(backend)
    try:
        async with asyncio.timeout(WAIT_TIMEOUT_S):
            await bus_delivered_reload(drain_deadline=0.05)
        await poll_until(hanging.is_set)
        assert shut_down_on[0] is not serving_thread, "the serving loop ran the replaced backend's shutdown"
    finally:
        collector_back.set()
