"""A run that fails before its hook acts on every attempt is held as failed, loudly, once its attempts are used."""

from __future__ import annotations

import asyncio
import logging

import pytest
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.hooks.runs.loud import HOOK_RUN_FAILED_EVENT_TOPIC
from tai42_skeleton.hooks.runs.sweep import sweep_tick
from tai42_skeleton.operations.tool_runs.supervisor import ToolRunDrainedError

from .conftest import flaky, get_run, held_run, hook, metric


async def test_attempts_used_up_fail_the_run_loudly(backend, world, hook_runs, clock, notices, caplog) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a"))
    await manager.register(hook("watch", topic=HOOK_RUN_FAILED_EVENT_TOPIC, tool="watcher"))
    world.interactions.parked_faults = [ConnectionError("store down") for _ in range(3)]
    failed_before = metric("tai42_hook_runs_failed_total")
    caplog.set_level(logging.ERROR, logger="tai42_skeleton.hooks.runs.loud")

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()
    for wait in (10, 20):
        clock.advance(wait)
        await sweep_tick()
        await hook_runs.drain()

    run = await get_run(manager, run_id)
    assert run is not None
    assert run.status == "failed"
    assert run.attempts == 3
    assert run.acted == ""
    assert run.last_error_kind == "unavailable"
    assert world.tools.of("probe") == []
    assert metric("tai42_hook_runs_failed_total") == failed_before + 1
    [record] = [r for r in caplog.records if run_id in r.getMessage()]
    assert record.levelno == logging.ERROR
    assert "acted=" in record.getMessage()
    assert [n for n in notices if run_id in n]
    # The failed-run event was kept as a run of the hook on its topic, which ran once.
    assert len(world.tools.of("watcher")) == 1


async def _next_attempt(manager, hook_runs, clock) -> None:
    clock.advance(manager.settings.run_retry_cap_seconds)
    await sweep_tick()
    await hook_runs.drain()


@pytest.mark.parametrize("own", [2, 4])
async def test_a_hook_gets_its_own_attempts_over_the_installations(
    own, backend, world, hook_runs, clock, caplog
) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a", run_max_attempts=own))
    world.interactions.parked_faults = [ConnectionError("store down") for _ in range(own)]
    caplog.set_level(logging.WARNING, logger="tai42_skeleton.hooks.runs.attempt")

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()
    for _ in range(own - 1):
        assert (await held_run(manager, run_id)).status == "pending"
        await _next_attempt(manager, hook_runs, clock)

    run = await held_run(manager, run_id)
    assert (run.status, run.attempts) == ("failed", own)
    retried = [r.getMessage() for r in caplog.records if "retrying in" in r.getMessage()]
    assert [f"attempt {n} of {own} failed" in text for n, text in enumerate(retried, start=1)] == [True] * (own - 1)


async def test_an_edit_of_the_hook_reaches_a_run_already_waiting(backend, world, hook_runs, clock) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a"))
    world.interactions.parked_faults = [ConnectionError("store down"), ConnectionError("store down")]

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()
    assert (await held_run(manager, run_id)).status == "pending"
    await manager.register(hook("a", run_max_attempts=2))
    await _next_attempt(manager, hook_runs, clock)

    run = await held_run(manager, run_id)
    assert (run.status, run.attempts) == ("failed", 2)


async def test_a_run_whose_hook_went_during_its_attempt_gets_the_installations_attempts(
    backend, world, hook_runs, clock, monkeypatch
) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a", run_max_attempts=1))

    async def _gone_then_down(_context):
        await manager.unregister("a")
        raise ConnectionError("store down")

    monkeypatch.setattr(world.interactions, "list_parked_for", _gone_then_down)
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()

    run = await held_run(manager, run_id)
    assert (run.status, run.attempts) == ("pending", 1)


async def test_attempts_that_cannot_be_read_leave_the_run_to_its_lease(
    backend, world, hook_runs, clock, monkeypatch, caplog
) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a"))
    held = asyncio.Event()
    world.interactions.parked_gate = held
    world.interactions.parked_faults = [ConnectionError("store down")]
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await wait_reached(world.interactions.parked_started, "the attempt's parked read")
    flaky(monkeypatch, manager, "list_hooks_by_topic", [ConnectionError("hooks store down")])
    held.set()
    await hook_runs.drain()

    assert (await held_run(manager, run_id)).status == "running"
    assert [r for r in caplog.records if "its attempts could not be read" in r.getMessage()]

    clock.advance(manager.settings.run_lease_seconds + 1)
    await sweep_tick()
    await hook_runs.drain()
    assert await get_run(manager, run_id) is None
    assert len(world.tools.of("probe")) == 1


async def test_an_interrupted_run_whose_attempts_cannot_be_read_is_left_to_its_lease(
    backend, world, hook_runs, clock, monkeypatch, caplog
) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a"))
    world.interactions.parked_faults = [ToolRunDrainedError("the epoch retires")]
    world.interactions.parked_gate = held = asyncio.Event()
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await wait_reached(world.interactions.parked_started, "the attempt's parked read")
    flaky(monkeypatch, manager, "list_hooks_by_topic", [ConnectionError("hooks store down")])
    held.set()
    await hook_runs.drain()

    assert (await held_run(manager, run_id)).status == "running"
    assert [r for r in caplog.records if "what it does next could not be decided" in r.getMessage()]

    clock.advance(manager.settings.run_lease_seconds + 1)
    await sweep_tick()
    await hook_runs.drain()
    assert await get_run(manager, run_id) is None
