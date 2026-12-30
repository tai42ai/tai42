"""A job does not wait for another job's result: the wait tools refuse inside a job and run outside one.

Every pool runs its jobs through the worker's ``perform_job`` (in the work-horse child on the
prefork pool, in the worker process on the others), and that is where a job is marked. Inside
a job the tools raise before they enqueue or wait, so a refused call leaves no job behind.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from rq.job import Job

from tai42_backend_rq import task_door, worker_pools

from .conftest import backend_tools, finished_job, stub_app

_REFUSED = "cannot wait for another job's result from inside a job: chain it with a callback instead"
_WAITS = ("the sync_task branch of 'sample_tool'", "backend_task_result")
_POOLS = (worker_pools.CustomRQWorker, worker_pools.CustomRQSimpleWorker)

tools = backend_tools()


async def sample_tool(text: str) -> str:
    """Echo ``text``."""
    return text


@pytest.fixture
def finished(rq_server: Any) -> Job:
    """A job that finished with ``done``, its result readable."""
    return finished_job(rq_server, "done")


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch, finished: Job) -> list[dict[str, Any]]:
    """Every job the tools queue, each the finished job."""
    calls: list[dict[str, Any]] = []

    async def submit(self: Any, args: Any, kwargs: dict[str, Any], options: Any, callback: Any) -> Job:
        calls.append(kwargs)
        return finished

    monkeypatch.setattr(task_door.RqTaskDoor, "submit", submit)
    return calls


def _call(name: str, job_id: str) -> Callable[[], Awaitable[Any]]:
    if name == "backend_task_result":
        return lambda: tools.backend_task_result(job_id, timeout=5)
    branch = stub_app.extensions.registered["sync_task"][1](sample_tool, "sample_tool", "doc")
    return lambda: branch(text="hi")


def _in_job(pool: type[Any], call: Callable[[], Awaitable[Any]], monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run ``call`` as the body of one job the ``pool`` worker performs, as rq runs a coroutine job."""
    outcome: list[Any] = []

    def vendor_perform_job(self: Any, job: Any, queue: Any) -> bool:
        loop = asyncio.new_event_loop()
        try:
            outcome.append(loop.run_until_complete(call()))
        finally:
            loop.close()
        return True

    for vendor in (worker_pools.Worker, worker_pools.SimpleWorker):
        monkeypatch.setattr(vendor, "perform_job", vendor_perform_job)
    assert object.__new__(pool).perform_job("job", "queue") is True
    return outcome[0]


@pytest.mark.parametrize("pool", _POOLS)
@pytest.mark.parametrize("name", _WAITS)
def test_a_wait_tool_refuses_inside_a_job(
    app: Any,
    enqueued: list[dict[str, Any]],
    finished: Job,
    monkeypatch: pytest.MonkeyPatch,
    pool: type[Any],
    name: str,
) -> None:
    with pytest.raises(RuntimeError) as refused:
        _in_job(pool, _call(name, finished.id), monkeypatch)

    assert str(refused.value) == f"{name} {_REFUSED}"
    assert enqueued == []


@pytest.mark.parametrize("name", _WAITS)
async def test_a_wait_tool_returns_the_result_outside_a_job(
    enqueued: list[dict[str, Any]], finished: Job, name: str
) -> None:
    assert await _call(name, finished.id)() == "done"


@pytest.mark.parametrize("pool", _POOLS)
def test_a_job_reads_another_jobs_finished_result_without_waiting(
    app: Any, finished: Job, monkeypatch: pytest.MonkeyPatch, pool: type[Any]
) -> None:
    """With no ``timeout`` the tool only reads the result's current state, which a job may do."""
    assert _in_job(pool, lambda: tools.backend_task_result(finished.id), monkeypatch) == "done"
