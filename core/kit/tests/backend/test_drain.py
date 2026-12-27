"""Warm drain on a recycle — the seam the whole design turns on.

A recycle self-sends SIGTERM. Through the composed chain that ONE signal now
reaches two subscribers: the runtime's drain request and the launcher's
main-task cancellation. The cancellation unwinds the coroutine driving the run
body, so unless the body is shielded and awaited to completion the recycle
SEVERS in-flight work instead of draining it — and the failure looks like a
clean exit.

Every test here asserts on ``"drained"``, which a run body appends only when it
RETURNED. A severed body never records it.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from collections.abc import Mapping
from typing import ClassVar

import pytest
from tai42_contract.backend.runtime import BackendRuntime

from tai42_kit.signals import STOP_SIGNALS, signal_chain
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until, poll_until_blocking

from .fakes import (
    FakeApp,
    FakeForkingBackend,
    FakeOnLoopBackend,
    FakeOnLoopReporter,
    FakeOnLoopWorker,
    FakeThreadReporter,
    FakeThreadWorker,
    RecordingRuntime,
    running_runtime,
)

_BACKENDS = [
    pytest.param(FakeOnLoopBackend, FakeOnLoopWorker, id="on-loop"),
    pytest.param(FakeForkingBackend, FakeThreadWorker, id="worker-thread"),
]

# The same two modes for a runtime that pulls no work.
_REPORTERS = [
    pytest.param(FakeOnLoopBackend, FakeOnLoopReporter, id="on-loop"),
    pytest.param(FakeForkingBackend, FakeThreadReporter, id="worker-thread"),
]


# A launch-subcommand map, annotated so a test class declares it as the ClassVar
# the base already types it as.
_Runtimes = Mapping[str, type[BackendRuntime]]


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _BACKENDS)
async def test_recycle_signal_drains_the_body_before_the_cancellation_unwinds(
    backend_cls: type[FakeOnLoopBackend], runtime_cls: type[RecordingRuntime], app: FakeApp
) -> None:
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["worker"]))
    # The launcher subscribes FIRST (it owns the process), so the chain delivers
    # the runtime's drain innermost-first and the cancellation after it — exactly
    # the ordering a real recycle produces.
    launcher = signal_chain.add(signal.SIGTERM, task.cancel, name="backend-main-task-cancel")
    try:
        app.lifecycle.mark_ready()
        runtime = await running_runtime(runtime_cls)

        signal_chain._dispatch(signal.SIGTERM)

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    finally:
        launcher.cancel()

    # The body RETURNED: the shield kept the cancellation from severing it.
    assert "drained" in runtime.calls
    # The drain was requested by the signal AND again on the cancellation path;
    # the contract makes that idempotent, so both are expected.
    assert runtime.calls.count("request_drain") == 2
    # Teardown ran last, after the body was out.
    assert runtime.calls.index("drained") < runtime.calls.index("aclose")
    assert runtime.calls[-1] == "aclose"
    assert task.cancelled()


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _BACKENDS)
async def test_cancellation_without_a_signal_still_drains(
    backend_cls: type[FakeOnLoopBackend], runtime_cls: type[RecordingRuntime], app: FakeApp
) -> None:
    # The cancellation is the only mover here (no signal), which is the shape a
    # host takes when it stops a backend from its own shutdown path.
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    assert runtime.calls.count("request_drain") == 1
    assert "drained" in runtime.calls
    assert runtime.calls[-1] == "aclose"


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _BACKENDS)
async def test_an_overrunning_drain_is_reported_and_abandoned(
    backend_cls: type[FakeOnLoopBackend],
    runtime_cls: type[RecordingRuntime],
    app: FakeApp,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Bounded and loud: a wedged engine must not hold teardown open, so the wait
    # is abandoned with an ERROR and the supervisor's kill becomes the backstop.
    class _ImpatientBackend(backend_cls):  # type: ignore[valid-type, misc]
        @property
        def drain_timeout(self) -> float:
            return 0.05

    backend = _ImpatientBackend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)
    runtime.drain_stalls = True

    with caplog.at_level(logging.ERROR, logger="tai42_kit.backend.base"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    # The budget is reported as configured, not rounded into a different number.
    assert "did not return within 0.05s of the drain request" in caplog.text
    assert runtime.calls.count("request_drain") == 1
    # The launch still unwound: teardown ran even though the body never left.
    assert runtime.calls[-1] == "aclose"
    assert "drained" not in runtime.calls

    # Let the abandoned body finish so it does not outlive the test.
    runtime.release()
    await asyncio.to_thread(_settle)


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _BACKENDS)
async def test_a_repeated_signal_escalates_from_drain_to_terminate(
    backend_cls: type[FakeOnLoopBackend], runtime_cls: type[RecordingRuntime], app: FakeApp
) -> None:
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)
    # An engine that does not honor the warm drain: only the cold stop ends it.
    runtime.drain_stalls = True

    signal_chain._dispatch(signal.SIGTERM)
    assert runtime.drain_requests == 1
    assert runtime.terminate_requests == 0

    signal_chain._dispatch(signal.SIGTERM)

    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert runtime.terminate_requests == 1
    assert "drained" in runtime.calls


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _BACKENDS)
async def test_a_repeated_cancellation_does_not_cut_the_wait_for_the_running_work(
    backend_cls: type[FakeOnLoopBackend], runtime_cls: type[RecordingRuntime], app: FakeApp
) -> None:
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)
    runtime.drain_stalls = True
    task.cancel()
    await poll_until(lambda: runtime.drain_requests == 1)

    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    assert "aclose" not in runtime.calls

    runtime.release()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert runtime.calls.index("drained") < runtime.calls.index("aclose")


async def test_a_repeated_cancellation_does_not_extend_the_drain_s_limit(
    app: FakeApp, caplog: pytest.LogCaptureFixture
) -> None:
    class _ImpatientBackend(FakeOnLoopBackend):
        @property
        def drain_timeout(self) -> float:
            return 0.3

    task = asyncio.create_task(_ImpatientBackend().launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(FakeOnLoopWorker)
    runtime.drain_stalls = True
    loop = asyncio.get_running_loop()
    asked_at = loop.time()

    with caplog.at_level(logging.ERROR, logger="tai42_kit.backend.base"):
        while not task.done() and loop.time() < asked_at + WAIT_TIMEOUT_S:
            task.cancel()
            await asyncio.sleep(0.02)

    assert task.cancelled()
    assert "did not return within 0.3s of the drain request" in caplog.text
    assert runtime.calls[-1] == "aclose"
    runtime.release()


async def test_a_runtime_with_no_cold_stop_keeps_draining(app: FakeApp, caplog: pytest.LogCaptureFixture) -> None:
    # The contract's default cold stop reports the gap and lets the warm drain
    # run out, rather than raising into the host's signal path.
    class _NoColdStopWorker(FakeOnLoopWorker):
        request_terminate = BackendRuntime.request_terminate

    class _NoColdStopBackend(FakeOnLoopBackend):
        runtimes: ClassVar[_Runtimes] = {"worker": _NoColdStopWorker}

    backend = _NoColdStopBackend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(_NoColdStopWorker)
    runtime.drain_stalls = True

    with caplog.at_level(logging.WARNING):
        signal_chain._dispatch(signal.SIGTERM)
        signal_chain._dispatch(signal.SIGTERM)

    assert "declares no cold stop" in caplog.text
    assert "cold shutdown requested (SIGTERM)" in caplog.text
    runtime.release()
    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)


async def test_sigint_is_wired_alongside_sigterm(app: FakeApp) -> None:
    backend = FakeOnLoopBackend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(FakeOnLoopWorker)

    assert signal_chain.subscribers(signal.SIGINT) == ("fake-on-loop-worker-drain",)
    signal_chain._dispatch(signal.SIGINT)

    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert runtime.drain_requests == 1


async def test_the_drain_is_wired_to_exactly_the_stop_signals(app: FakeApp) -> None:
    # The stop pair has one owner: the wiring subscribes what the signals module names.
    backend = FakeOnLoopBackend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(FakeOnLoopWorker)

    wired = {sig for sig in signal.Signals if "fake-on-loop-worker-drain" in signal_chain.subscribers(sig)}

    runtime.release()
    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert wired == set(STOP_SIGNALS)


async def test_the_wiring_leaves_the_chain_when_the_body_is_out(app: FakeApp) -> None:
    # The subscriptions are scoped to the run body: leaving them behind would
    # keep a dead runtime's drain in every later signal's delivery.
    backend = FakeOnLoopBackend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(FakeOnLoopWorker)
    assert signal_chain.subscribers(signal.SIGTERM) == ("fake-on-loop-worker-drain",)

    runtime.release()
    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    assert signal_chain.subscribers(signal.SIGTERM) == ()


async def test_wiring_survives_an_environment_that_refuses_signal_handlers(
    app: FakeApp, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Off the main thread there is no handler to install; shutdown
    # then arrives as a cancellation, which still drains.
    loop = asyncio.get_running_loop()

    def _refuse(sig, callback, *args):
        raise RuntimeError("add_signal_handler() can only be called from the main thread")

    monkeypatch.setattr(loop, "add_signal_handler", _refuse)
    backend = FakeOnLoopBackend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    with caplog.at_level(logging.WARNING, logger="tai42_kit.backend.base"):
        runtime = await running_runtime(FakeOnLoopWorker)

    assert "cannot install SIGTERM handler for fake-on-loop shutdown" in caplog.text
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert "drained" in runtime.calls


def _settle() -> None:
    """Wait until an abandoned daemon body, released, has finished off-loop."""
    poll_until_blocking(lambda: not any(thread.name.startswith("tai-backend-") for thread in threading.enumerate()))


# -- the runtimes that pull no work --------------------------------------------


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _REPORTERS)
async def test_a_cancelled_runtime_that_pulls_no_work_is_asked_to_return_and_awaited(
    backend_cls: type[FakeOnLoopBackend], runtime_cls: type[RecordingRuntime], app: FakeApp
) -> None:
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["reporter"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    assert runtime.calls == ["build", "run", "request_drain", "drained", "aclose"]
    assert signal_chain.subscribers(signal.SIGTERM) == ()


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _REPORTERS)
async def test_a_stop_signal_asks_a_runtime_that_pulls_no_work_to_return(
    backend_cls: type[FakeOnLoopBackend], runtime_cls: type[RecordingRuntime], app: FakeApp
) -> None:
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["reporter"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)

    signal_chain._dispatch(signal.SIGTERM)

    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert runtime.calls == ["build", "run", "request_drain", "drained", "aclose"]


@pytest.mark.parametrize(("backend_cls", "runtime_cls"), _REPORTERS)
async def test_a_body_that_pulls_no_work_and_outlasts_its_window_is_abandoned_and_reported(
    backend_cls: type[FakeOnLoopBackend],
    runtime_cls: type[RecordingRuntime],
    app: FakeApp,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tai42_kit.backend.base.DRAIN_MARGIN_SECONDS", 0.0)
    monkeypatch.setattr(runtime_cls, "drain_window", 0.05)
    backend = backend_cls()
    task = asyncio.create_task(backend.launch(["reporter"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(runtime_cls)
    runtime.drain_stalls = True

    with caplog.at_level(logging.ERROR, logger="tai42_kit.backend.base"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    assert "reporter: the run body did not return within 0.05s of the drain request" in caplog.text
    assert runtime.calls == ["build", "run", "request_drain", "aclose"]

    runtime.release()
    await asyncio.to_thread(_settle)


async def test_a_body_that_pulls_no_work_and_returns_closes_cleanly(app: FakeApp) -> None:
    backend = FakeOnLoopBackend()
    task = asyncio.create_task(backend.launch(["reporter"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(FakeOnLoopReporter)

    runtime.release()
    await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    assert runtime.calls == ["build", "run", "drained", "aclose"]


# -- releasing engine resources on the way out --------------------------------


class _AcloseFails(FakeOnLoopWorker):
    async def aclose(self) -> None:
        await super().aclose()
        raise RuntimeError("the connection would not close")


class _AcloseCancels(FakeOnLoopWorker):
    async def aclose(self) -> None:
        await super().aclose()
        raise asyncio.CancelledError


async def test_a_failing_aclose_never_replaces_the_reason_the_launch_is_unwinding(
    app: FakeApp, caplog: pytest.LogCaptureFixture
) -> None:
    # The body's failure is what an operator has to see; a teardown failure on top
    # of it is a second fact, reported, not a substitute for the first.
    class _Worker(_AcloseFails):
        def __init__(self, args) -> None:
            super().__init__(args)
            self.body_error = RuntimeError("the engine died mid-run")

    class _Backend(FakeOnLoopBackend):
        runtimes: ClassVar[_Runtimes] = {"worker": _Worker}

    app.lifecycle.mark_ready()
    with (
        caplog.at_level(logging.ERROR, logger="tai42_kit.backend.base"),
        pytest.raises(RuntimeError, match="the engine died mid-run"),
    ):
        await asyncio.wait_for(_Backend().launch(["worker"]), timeout=WAIT_TIMEOUT_S)

    assert "releasing engine resources failed while the launch was already unwinding" in caplog.text
    assert "the connection would not close" in caplog.text


async def test_a_failing_aclose_on_the_clean_path_propagates(app: FakeApp) -> None:
    # Nothing is being unwound here, so there is no cause to protect: an engine
    # that cannot release its resources is the failure.
    class _Backend(FakeOnLoopBackend):
        runtimes: ClassVar[_Runtimes] = {"worker": _AcloseFails}

    task = asyncio.create_task(_Backend().launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(_AcloseFails)
    runtime.release()

    with pytest.raises(RuntimeError, match="the connection would not close"):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)


async def test_a_cancelled_aclose_after_an_overrun_is_expected_noise(
    app: FakeApp, caplog: pytest.LogCaptureFixture
) -> None:
    # The engine was still holding the loop when the drain wait was given up, so a
    # cancellation out of its teardown says nothing new — WARNING, not ERROR, and
    # the launch still ends as the cancellation it was.
    class _Backend(FakeOnLoopBackend):
        @property
        def drain_timeout(self) -> float:
            return 0.05

        runtimes: ClassVar[_Runtimes] = {"worker": _AcloseCancels}

    task = asyncio.create_task(_Backend().launch(["worker"]))
    app.lifecycle.mark_ready()
    runtime = await running_runtime(_AcloseCancels)
    runtime.drain_stalls = True

    with caplog.at_level(logging.DEBUG, logger="tai42_kit.backend.base"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)

    assert task.cancelled()
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("releasing engine resources was cancelled after the drain overran" in r.message for r in warnings)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR and "releasing engine" in r.message]

    runtime.release()
    await asyncio.to_thread(_settle)


async def test_a_thread_body_that_pulls_no_work_and_raises_surfaces_on_the_loop(app: FakeApp) -> None:
    class _FailingReporter(FakeThreadReporter):
        def __init__(self, args) -> None:
            super().__init__(args)
            self.body_error = RuntimeError("the exporter died on its own thread")

    class _Backend(FakeForkingBackend):
        runtimes: ClassVar[_Runtimes] = {"reporter": _FailingReporter}

    app.lifecycle.mark_ready()
    with pytest.raises(RuntimeError, match="the exporter died on its own thread"):
        await asyncio.wait_for(_Backend().launch(["reporter"]), timeout=WAIT_TIMEOUT_S)

    runtime = _FailingReporter.latest
    assert runtime is not None
    assert runtime.calls == ["build", "run", "aclose"]


async def test_a_genuine_cancellation_out_of_aclose_is_re_raised(app: FakeApp) -> None:
    # No overrun, so this cancellation is real: it arrived while teardown ran and
    # the caller must still see it. The reason the launch was unwinding survives on
    # it as ``__context__`` rather than being replaced.
    class _Worker(_AcloseCancels):
        def __init__(self, args) -> None:
            super().__init__(args)
            self.body_error = RuntimeError("the engine died mid-run")

    class _Backend(FakeOnLoopBackend):
        runtimes: ClassVar[_Runtimes] = {"worker": _Worker}

    app.lifecycle.mark_ready()
    with pytest.raises(asyncio.CancelledError) as exc:
        await asyncio.wait_for(_Backend().launch(["worker"]), timeout=WAIT_TIMEOUT_S)

    assert isinstance(exc.value.__context__, RuntimeError)
    assert str(exc.value.__context__) == "the engine died mid-run"


async def test_a_relaunch_after_an_overrun_starts_from_a_clean_drain_state(app: FakeApp) -> None:
    # ``_drain_overran`` decides whether a cancelled ``aclose`` is expected noise or
    # a real cancellation, so a launch that overran must not leave the next one
    # absorbing a genuine one.
    class _Backend(FakeOnLoopBackend):
        @property
        def drain_timeout(self) -> float:
            return 0.05

        runtimes: ClassVar[_Runtimes] = {"worker": FakeOnLoopWorker}

    backend = _Backend()
    task = asyncio.create_task(backend.launch(["worker"]))
    app.lifecycle.mark_ready()
    stalled = await running_runtime(FakeOnLoopWorker)
    stalled.drain_stalls = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=WAIT_TIMEOUT_S)
    assert backend._drain_overran is True
    stalled.release()
    await asyncio.sleep(0)

    FakeOnLoopWorker.latest = None
    second = asyncio.create_task(backend.launch(["worker"]))
    runtime = await running_runtime(FakeOnLoopWorker)

    assert backend._drain_overran is False

    runtime.release()
    await asyncio.wait_for(second, timeout=WAIT_TIMEOUT_S)
