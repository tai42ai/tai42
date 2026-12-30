"""A job does not wait for another job's result: the wait tools refuse inside a job and run outside one.

Inside a celery job the tools raise before they dispatch or wait, so a refused call leaves no
task behind; the job chains the next task with a callback instead. The refusal holds on every
pool, the green ones included, where celery's own guard against a wait inside a task is off.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from celery import _state, states
from celery.concurrency import gevent
from celery.result import AsyncResult, assert_will_not_block

from tai42_backend_celery.core import inspection, task_door
from tai42_backend_celery.core.tasks import tool_execution

from .conftest import ReleaseRecorder, stub_app_instance

_REFUSED = "cannot wait for another job's result from inside a job: chain it with a callback instead"


def sample_tool(text: str) -> str:
    """Echo ``text``."""
    return text


class _StoredResults:
    """Stand-in for celery's result backend, holding one finished task's stored result."""

    READY_STATES = states.READY_STATES

    def __init__(self, status: str, result: Any) -> None:
        self._meta = {"status": status, "result": result}

    def get_task_meta(self, task_id: str) -> dict[str, Any]:
        return self._meta

    def meta_from_decoded(self, meta: dict[str, Any]) -> dict[str, Any]:
        return meta

    def add_pending_result(self, result: Any) -> None:
        pass

    def remove_pending_result(self, result: Any) -> None:
        pass

    def wait_for_pending(self, result: Any, **_options: Any) -> Any:
        return result.maybe_throw()


def _stored(status: str = "SUCCESS", result: Any = "done") -> Callable[..., AsyncResult]:
    """Celery's own ``AsyncResult`` over a finished task's stored result."""
    return lambda task_id, app=None: AsyncResult(task_id, app=app, backend=_StoredResults(status, result))


class _FakeTask:
    """Records each dispatch and answers it with the finished task."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def apply_async(self, args: Any = None, kwargs: Any = None, **opts: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(id="task-1", backend=ReleaseRecorder())


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeTask:
    task = _FakeTask()
    monkeypatch.setattr(task_door, "tool_execution", task)
    for module in (inspection, task_door):
        monkeypatch.setattr(module, "AsyncResult", _stored())
    return task


async def _sync_task() -> Any:
    _kind, sync_task = stub_app_instance.extensions.registered["sync_task"]
    return await sync_task(sample_tool, "sample_tool", "doc")(text="hi")


async def _task_result() -> Any:
    return await stub_app_instance.tools.registered["backend_task_result"]("task-1", timeout=5)


_WAITS: dict[str, Callable[[], Any]] = {
    "the sync_task branch of 'sample_tool'": _sync_task,
    "backend_task_result": _task_result,
}


def _in_job(call: Callable[[], Any]) -> Any:
    """Run ``call`` as the body of a job of the tool-execution task."""
    try:
        return tool_execution.run_async(call())
    finally:
        tool_execution.close_loop()


@pytest.mark.parametrize("name", list(_WAITS))
def test_a_wait_tool_refuses_inside_a_job(fake: _FakeTask, name: str) -> None:
    with pytest.raises(RuntimeError) as refused:
        _in_job(_WAITS[name])

    assert str(refused.value) == f"{name} {_REFUSED}"
    assert fake.calls == []


@pytest.mark.parametrize("name", list(_WAITS))
async def test_a_wait_tool_returns_the_result_outside_a_job(fake: _FakeTask, name: str) -> None:
    assert await _WAITS[name]() == "done"


@pytest.fixture
def celerys_guard_on() -> Iterator[None]:
    """Celery's own refusal of a ``get`` inside a task, as a worker's prefork and solo pools arm it."""
    before = _state.task_join_will_block()
    _state._set_task_join_will_block(True)
    yield
    _state._set_task_join_will_block(before)


async def _read() -> Any:
    return await stub_app_instance.tools.registered["backend_task_result"]("task-1")


@pytest.mark.usefixtures("celerys_guard_on")
def test_a_job_reads_another_jobs_finished_result_without_waiting(fake: _FakeTask) -> None:
    """With no ``timeout`` the tool only reads the result's current state, which a job may do."""
    assert _in_job(_read) == "done"


@pytest.mark.usefixtures("celerys_guard_on")
def test_a_job_reads_another_jobs_own_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inspection, "AsyncResult", _stored("FAILURE", ValueError("boom")))

    with pytest.raises(ValueError, match="boom"):
        _in_job(_read)


def test_a_wait_tool_refuses_inside_a_job_with_celerys_own_guard_off(
    fake: _FakeTask, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The green pools (``gevent``, ``eventlet``) turn celery's own guard off; the job still may not wait."""
    monkeypatch.setattr(_state, "_task_join_will_block", gevent.TaskPool.task_join_will_block)
    assert_will_not_block()

    for name, call in _WAITS.items():
        with pytest.raises(RuntimeError) as refused:
            _in_job(call)
        assert str(refused.value) == f"{name} {_REFUSED}"
    assert fake.calls == []
