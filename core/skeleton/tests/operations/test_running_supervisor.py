"""``running_supervisor``: the enrolled supervisor a run's code belongs to, and what a snapshot of its context keeps."""

from __future__ import annotations

import asyncio
import contextvars
import gc
import importlib
import weakref
from typing import Any

# The number of the epoch every enrolled run here is admitted by.
_ADMITTING_EPOCH = 7


def _in_flight() -> Any:
    """The registry module of the running supervisors."""
    return importlib.import_module("tai42_skeleton.operations.tool_runs.in_flight")


async def test_a_finished_supervisor_is_not_kept_by_a_snapshot_of_its_context() -> None:
    in_flight = _in_flight()
    snapshots: list[contextvars.Context] = []
    seen_inside: list[bool] = []

    async def run() -> None:
        found = in_flight.running_supervisor()
        seen_inside.append(found is not None and found[0] is asyncio.current_task())
        snapshots.append(contextvars.copy_context())

    task = asyncio.create_task(run())
    in_flight._enroll_supervisor(task, _ADMITTING_EPOCH)
    task.add_done_callback(in_flight._discard_supervisor)
    await task
    finished = weakref.ref(task)
    del task
    await asyncio.sleep(0)
    gc.collect()

    assert seen_inside == [True]
    assert snapshots
    assert finished() is None
    assert snapshots[0].run(in_flight.running_supervisor) is None


async def test_the_supervisor_is_found_in_a_task_its_run_spawned() -> None:
    in_flight = _in_flight()
    found: list[Any] = []

    async def child() -> None:
        found.append(in_flight.running_supervisor())

    async def run() -> None:
        await asyncio.create_task(child())

    task = asyncio.create_task(run())
    in_flight._enroll_supervisor(task, _ADMITTING_EPOCH)
    task.add_done_callback(in_flight._discard_supervisor)
    await task

    assert found == [(task, _ADMITTING_EPOCH)]
    assert in_flight.running_supervisor() is None
