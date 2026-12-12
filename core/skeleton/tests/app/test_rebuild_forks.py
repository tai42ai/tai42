"""A fork made in a context emptied of its caller still belongs to the rebuild it runs under.

The re-import's steps run in contexts emptied of the driving request — the serving-app step
(``_outside_any_request``) and the deferred tail of an engaged generation's retire — and the
process's fork gate must still recognise a fork there as the rebuild's own, never as a job
racing it.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os

import pytest
from tai42_kit.fork_gate import fork_gate
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.app import epoch_retire
from tai42_skeleton.app.epoch import Epoch, _outside_any_request

from .._fork_timing import fork_and_time, forks_guarded

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is not available on this platform")

_request_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_scope", default=None)


@pytest.mark.usefixtures(forks_guarded.__name__)
async def test_a_fork_in_the_serving_app_step_does_not_wait_on_its_rebuild(caplog: pytest.LogCaptureFixture) -> None:
    _request_scope.set("the driving request")

    async def step() -> float:
        assert _request_scope.get() is None
        return fork_and_time()

    with caplog.at_level(logging.ERROR, logger="tai42_kit.fork_gate"):
        async with fork_gate.exclusive_async(timeout=WAIT_TIMEOUT_S):
            waited = await _outside_any_request(step)

    assert waited < WAIT_TIMEOUT_S
    assert "could not enter" not in caplog.text


@pytest.mark.usefixtures(forks_guarded.__name__)
async def test_a_fork_in_the_deferred_retire_tail_does_not_wait_on_its_rebuild(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _request_scope.set("the driving request")
    forked: list[float] = []

    async def tail(old: Epoch, retired: int, budget: float) -> None:
        assert _request_scope.get() is None
        forked.append(fork_and_time())

    async def no_pool_drain(epoch: int, deadline: float) -> None:
        return None

    monkeypatch.setattr(epoch_retire, "_deferred_drain_and_close", tail)
    monkeypatch.setattr(epoch_retire, "drain_epoch", no_pool_drain)
    old = Epoch(number=7)
    driver = asyncio.current_task()
    assert driver is not None
    old.driving_tasks.add(driver)

    with caplog.at_level(logging.ERROR, logger="tai42_kit.fork_gate"):
        async with fork_gate.exclusive_async(timeout=WAIT_TIMEOUT_S):
            await epoch_retire.retire_epoch(old, 7, 1.0)
            (deferred,) = epoch_retire.deferred_retires()
            await deferred

    (waited,) = forked
    assert waited < WAIT_TIMEOUT_S
    assert "could not enter" not in caplog.text


async def test_a_task_the_serving_app_step_starts_is_not_the_work_of_the_job_that_drove_the_rebuild() -> None:
    """A long-lived task the step creates (a lifespan supervisor, a periodic loop) outlives the
    rebuild and the job that drove it: once the rebuild has left, a job span it enters is a span
    of its own, not one nested in the driving job's."""
    later = asyncio.Event()

    async def outlives() -> int:
        await park_until(later)
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S):
            return fork_gate.live_spans

    async def step() -> asyncio.Task[int]:
        return asyncio.create_task(outlives())

    async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S):
        async with fork_gate.exclusive_async(timeout=WAIT_TIMEOUT_S):
            task = await _outside_any_request(step)
        later.set()
        assert await asyncio.wait_for(task, WAIT_TIMEOUT_S) == 2


async def test_the_deferred_retire_tail_of_a_rebuild_a_job_drove_is_not_that_jobs_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deferred tail outlives the rebuild and the job that drove it: a wait it parks leaves
    the driving job's span counted, and a job span it enters is a span of its own."""
    later = asyncio.Event()
    seen: dict[str, int] = {}

    async def tail(old: Epoch, retired: int, budget: float) -> None:
        await park_until(later)
        async with fork_gate.parked_span(timeout=WAIT_TIMEOUT_S):
            seen["parked"] = fork_gate.live_spans
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S):
            seen["own span"] = fork_gate.live_spans

    async def no_pool_drain(epoch: int, deadline: float) -> None:
        return None

    monkeypatch.setattr(epoch_retire, "_deferred_drain_and_close", tail)
    monkeypatch.setattr(epoch_retire, "drain_epoch", no_pool_drain)
    old = Epoch(number=8)
    driver = asyncio.current_task()
    assert driver is not None
    old.driving_tasks.add(driver)

    async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S):
        async with fork_gate.exclusive_async(timeout=WAIT_TIMEOUT_S):
            await epoch_retire.retire_epoch(old, 8, 1.0)
            (deferred,) = epoch_retire.deferred_retires()
        later.set()
        await asyncio.wait_for(deferred, WAIT_TIMEOUT_S)

    assert seen == {"parked": 1, "own span": 2}
