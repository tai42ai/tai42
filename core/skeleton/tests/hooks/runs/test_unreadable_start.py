"""A run whose stored start its models refuse fails alone, on its retry too; every other run is claimed and run."""

from __future__ import annotations

import json

import pytest
from tai42_contract.interactions import VisitAct

from tai42_skeleton.hooks.runs import spawn as spawn_module
from tai42_skeleton.hooks.runs.models import StartSpec
from tai42_skeleton.hooks.runs.spawn import spawn_attempt
from tai42_skeleton.hooks.runs.sweep import sweep_tick
from tai42_skeleton.operations.errors import NotFoundError

from .conftest import all_runs, as_process, held_run, hook, operator

_START = StartSpec(tool="probe", input={}, extras={}, state_context=None, state_binding=None)
_REFUSED_START = json.dumps({**json.loads(_START.to_json()), "state_context": {"no_such_field": 1}})


async def _set_start(backend, manager, run_id: str, start: str) -> None:
    if backend.redis is None:
        manager._runs[run_id]["start"] = start
    else:
        await backend.redis.hset(manager.settings.hook_run_key(run_id), "start", start)


async def _due_beside_good_ones(backend, manager, world, monkeypatch) -> tuple[str, list[str]]:
    """One run that started its tool and whose start cannot be read, due with two that did not act yet."""
    await manager.register(hook("a"))
    as_process(monkeypatch, "dead-host:1:aaaa")
    monkeypatch.setattr(spawn_module, "spawn_attempt", lambda job: None)
    ids = [(await manager.on_event("t", {"n": n})).run_ids[0] for n in range(3)]
    assert await manager._mark_acted(ids[0], "dead-host:1:aaaa", VisitAct("start", (), "before"), _START)
    await _set_start(backend, manager, ids[0], _REFUSED_START)
    as_process(monkeypatch, "live-host:2:bbbb")
    monkeypatch.setattr(spawn_module, "spawn_attempt", spawn_attempt)
    return ids[0], ids[1:]


@pytest.fixture
async def failed_alone(backend, world, hook_runs, clock, monkeypatch, notices):
    """The state after one sweep of the bad run and the good ones: the manager and the bad run's id."""
    manager = hook_runs.use(backend.manager())
    bad, _good = await _due_beside_good_ones(backend, manager, world, monkeypatch)
    clock.advance(manager.settings.run_lease_seconds + 1)
    await sweep_tick()
    await hook_runs.drain()
    return manager, bad


async def test_every_run_is_listed_beside_it(backend, world, hook_runs, clock, monkeypatch) -> None:
    manager = hook_runs.use(backend.manager())
    bad, good = await _due_beside_good_ones(backend, manager, world, monkeypatch)
    assert {run.id for run in await all_runs(manager)} == {bad, *good}


async def test_the_runs_claimed_with_it_run_and_it_fails_with_why(failed_alone, world, notices) -> None:
    manager, bad = failed_alone
    [left] = await all_runs(manager)
    assert (left.id, left.status, left.acted) == (bad, "failed", "start")
    assert left.last_error == "interrupted after the hook acted (start)"
    assert len(world.tools.calls) == 2
    assert [notice for notice in notices if bad in notice]


async def test_a_retry_of_it_fails_again_with_why(failed_alone, world, hook_runs, monkeypatch) -> None:
    manager, bad = failed_alone
    await operator(monkeypatch, manager).retry_hook_run(bad)
    await hook_runs.drain()
    run = await held_run(manager, bad)
    assert run.status == "failed"
    assert run.last_error is not None
    assert f"the stored start of hook run {bad} cannot be read" in run.last_error
    assert "no_such_field" in run.last_error
    assert len(world.tools.calls) == 2


async def test_it_is_discarded_by_the_door_that_discards_runs(failed_alone, monkeypatch) -> None:
    manager, bad = failed_alone
    doors = operator(monkeypatch, manager)
    await doors.discard_hook_run(bad)
    assert await all_runs(manager) == []
    with pytest.raises(NotFoundError):
        await doors.discard_hook_run(bad)
