"""The interrupted-attempt rule: what a job freed with no verdict does next, and its bound on attempts.

A job whose hook has not acted runs again until its attempts are used up; every acted job fails. The lease
reclaim, the drain interruption and the shutdown stop all decide by this one rule.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.hooks.managers.base_hooks_manager import HOOK_DOOR
from tai42_skeleton.hooks.runs import attempt as attempt_module
from tai42_skeleton.hooks.runs import spawn as spawn_module
from tai42_skeleton.hooks.runs.attempt import interrupted_failure
from tai42_skeleton.hooks.runs.models import HookRun
from tai42_skeleton.hooks.runs.spawn import spawn_attempt
from tai42_skeleton.hooks.runs.sweep import stop_hook_runs_sweep, sweep_tick

from .conftest import START, as_process, blocked, get_run, held_run, hook


def _job(acted) -> HookRun:
    return HookRun(
        id="r-1",
        topic="t",
        hook="a",
        payload={},
        status="running",
        attempts=1,
        next_attempt_at=START,
        created_at=START,
        door=HOOK_DOOR.name,
        claimed_by="me",
        acted=acted,
        acted_ids=("i1",) if acted in ("cancel", "resume", "take") else (),
        claim_intent=None,
    )


async def test_a_job_whose_hook_has_not_acted_runs_again(memory_backend, world, hook_runs) -> None:
    hook_runs.use(memory_backend.manager(run_max_attempts=3))
    assert await interrupted_failure(_job(""), "", attempts_used=3) is None


@pytest.mark.parametrize("acted", ["start", "cancel", "resume", "take"])
async def test_a_job_whose_hook_acted_fails_naming_the_act(acted, memory_backend, world, hook_runs) -> None:
    hook_runs.use(memory_backend.manager(run_max_attempts=3))
    failure = await interrupted_failure(_job(acted), acted, attempts_used=2)
    assert failure == f"interrupted after the hook acted ({acted})"


async def test_used_up_attempts_fail_a_job_whose_hook_has_not_acted(memory_backend, world, hook_runs) -> None:
    hook_runs.use(memory_backend.manager(run_max_attempts=3))
    failure = await interrupted_failure(_job(""), "", attempts_used=4)
    assert failure == "interrupted on attempt 3 of 3 and no attempts remain"


@pytest.mark.parametrize("own", [1, 5])
async def test_the_hooks_own_attempts_stand_over_the_installations(own, memory_backend, world, hook_runs) -> None:
    manager = hook_runs.use(memory_backend.manager(run_max_attempts=3))
    await manager.register(hook("a", run_max_attempts=own))
    job = _job("")
    assert await interrupted_failure(job, "", attempts_used=own) is None
    failure = await interrupted_failure(job, "", attempts_used=own + 1)
    assert failure == f"interrupted on attempt {own} of {own} and no attempts remain"


# -- every path decides by the same rule ------------------------------------------------


@pytest.fixture
def rule_calls(monkeypatch) -> list[tuple[str, int]]:
    seen: list[tuple[str, int]] = []
    real = attempt_module.interrupted_failure

    async def _spy(job, acted, *, attempts_used):
        seen.append((acted, attempts_used))
        return await real(job, acted, attempts_used=attempts_used)

    monkeypatch.setattr(attempt_module, "interrupted_failure", _spy)
    return seen


async def test_the_reclaim_passes_the_claimed_attempt_count(
    backend, world, hook_runs, clock, monkeypatch, rule_calls
) -> None:
    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    as_process(monkeypatch, "dead-host:1:aaaa")
    monkeypatch.setattr(spawn_module, "spawn_attempt", lambda job: None)
    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    as_process(monkeypatch, "live-host:2:bbbb")
    monkeypatch.setattr(spawn_module, "spawn_attempt", spawn_attempt)

    clock.advance(manager.settings.run_lease_seconds + 1)
    await sweep_tick()
    await hook_runs.drain()

    # The reclaim's claim counted attempt 2; the rule is asked with that count.
    assert rule_calls == [("", 2)]
    assert await get_run(manager, run_id) is None


async def test_the_shutdown_passes_the_next_attempt_count(backend, world, hook_runs, clock, rule_calls) -> None:
    manager = hook_runs.use(backend.manager(run_shutdown_grace_seconds=0.05))
    await manager.register(hook("a"))
    world.interactions.parked_gate = asyncio.Event()

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await wait_reached(world.interactions.parked_started, "the parked listing")
    await stop_hook_runs_sweep()

    assert rule_calls == [("", 2)]
    assert (await held_run(manager, run_id)).status == "pending"


async def test_the_drain_passes_the_next_attempt_count(
    backend, world, tool_runs_store, hook_runs, clock, rule_calls
) -> None:
    from tai42_skeleton.operations.tool_runs.supervisor import drain_supervisors

    manager = hook_runs.use(backend.manager())
    await manager.register(hook("a"))
    gate, started = asyncio.Event(), asyncio.Event()
    world.tools.behave["probe"] = blocked(gate, started)

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await wait_reached(started, "the tool's start")
    await drain_supervisors(reason="r")
    await hook_runs.drain()

    assert rule_calls == [("start", 2)]
    run = await held_run(manager, run_id)
    assert (run.status, run.acted) == ("failed", "start")


# -- a job whose every attempt is lost is bounded ----------------------------------------


class _HolderDied(BaseException):
    """Ends an attempt task with no verdict, as the death of the process holding it would."""


async def test_a_job_whose_holder_dies_before_the_hook_acts_every_attempt_is_claimed_max_attempts_times(
    backend, world, hook_runs, clock, notices
) -> None:
    manager = hook_runs.use(backend.manager(run_max_attempts=3))
    await manager.register(hook("a"))
    world.interactions.parked_faults = [_HolderDied() for _ in range(6)]

    [run_id] = (await manager.on_event("t", {"n": 1})).run_ids
    await hook_runs.drain()
    for _ in range(6):
        clock.advance(manager.settings.run_lease_seconds + 1)
        await sweep_tick()
        await hook_runs.drain()

    assert len(world.interactions.parked_reads) == 3
    assert world.tools.calls == []
    run = await get_run(manager, run_id)
    assert run is not None
    assert (run.status, run.acted) == ("failed", "")
    assert run.last_error == "interrupted on attempt 3 of 3 and no attempts remain"
    assert [n for n in notices if run_id in n]
