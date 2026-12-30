"""A job does not wait for another job's result: the wait tools refuse inside a job and run outside one.

Inside an arq job the tools raise before they enqueue or wait, so a refused call leaves no job
behind; the job chains the next job with a callback instead.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from arq.jobs import JobStatus, serialize_result
from tai42_contract.interactions import ParkSignal, ResumeBuffered, ResumeHandedOff, RunEnd, SuspendedInteraction

from tai42_backend_arq import inspection, task_door, worker
from tai42_backend_arq.settings import job_deserializer, job_serializer

from .conftest import StubApp, backend_tools

_REFUSED = "cannot wait for another job's result from inside a job: chain it with a callback instead"
_SYNC_BRANCH = "the sync_task branch of 'sample_tool'"


async def sample_tool(text: str) -> str:
    """Echo ``text``."""
    return text


class _FakeArq:
    """Records enqueue calls and answers each with a job whose result is ``done``."""

    job_deserializer = None

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(args)
        return self.job()

    @staticmethod
    def job() -> Any:
        """A job whose status is complete and whose result is ``done``."""

        class _Job:
            job_id = "job-1"

            async def status(self) -> JobStatus:
                return JobStatus.complete

            async def result(self, timeout: float | None = None) -> Any:
                return "done"

        return _Job()


class _StoredResultArq:
    """Queues every job as ``job-1``, whose stored result is ``stored``."""

    job_deserializer = staticmethod(job_deserializer)

    def __init__(self, stored: bytes) -> None:
        self._stored = stored

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
        return _FakeArq.job()

    def pipeline(self, transaction: bool = True) -> Any:
        return self

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def get(self, key: str) -> None:
        return None

    def zscore(self, queue: str, job_id: str) -> None:
        return None

    async def execute(self) -> list[Any]:
        return [self._stored, None]


@pytest.fixture
def fake(bind_pool: Callable[[Any], None], monkeypatch: pytest.MonkeyPatch) -> _FakeArq:
    arq = _FakeArq()
    bind_pool(arq)

    async def handle(redis: Any, job_id: str) -> Any:
        return await arq.enqueue_job(job_id)

    monkeypatch.setattr(inspection, "job_handle", handle)
    monkeypatch.setattr(task_door, "Job", lambda job_id, redis, **_: _FakeArq.job())
    return arq


def _waits(stub_app: StubApp) -> dict[str, Callable[[], Awaitable[Any]]]:
    _kind, sync_task = stub_app.extensions.registered["sync_task"]
    branch = sync_task(sample_tool, "sample_tool", "doc")
    return {
        _SYNC_BRANCH: lambda: branch(text="hi"),
        "backend_task_result": lambda: backend_tools().backend_task_result("job-1", timeout=5),
    }


async def _in_job(call: Callable[[], Awaitable[Any]]) -> Any:
    async def body(ctx: dict[str, Any]) -> Any:
        return await call()

    return await worker._in_job_span(body).coroutine({})


@pytest.mark.parametrize("name", [_SYNC_BRANCH, "backend_task_result"])
async def test_a_wait_tool_refuses_inside_a_job(fake: _FakeArq, stub_app: StubApp, name: str) -> None:
    with pytest.raises(RuntimeError) as refused:
        await _in_job(_waits(stub_app)[name])

    assert str(refused.value) == f"{name} {_REFUSED}"
    assert fake.calls == []


@pytest.mark.parametrize("name", [_SYNC_BRANCH, "backend_task_result"])
async def test_a_wait_tool_returns_the_result_outside_a_job(fake: _FakeArq, stub_app: StubApp, name: str) -> None:
    assert await _waits(stub_app)[name]() == "done"


async def test_a_job_reads_another_jobs_finished_result_without_waiting(fake: _FakeArq) -> None:
    """With no ``timeout`` the tool only reads the result's current state, which a job may do."""
    assert await _in_job(lambda: backend_tools().backend_task_result("job-1")) == "done"


def _stored(result: Any) -> bytes:
    """``result`` as arq stores a finished job's."""
    stored = serialize_result(
        "tool_execution", (), {}, 1, 0, True, result, 0, 0, "ref", "arq:queue", "job-1", serializer=job_serializer
    )
    assert stored is not None
    return stored


@pytest.mark.parametrize(
    "signal",
    [
        SuspendedInteraction(
            interaction_id="i-1",
            expiry_at=datetime(2030, 1, 1, tzinfo=UTC),
            resume_owner="assistant_resume",
            interaction_ids=["i-1", "i-2"],
            caller_interaction_ids=["i-2"],
        ),
        ResumeBuffered(remaining_ids=["i-3"], resume_owner="assistant_resume"),
        ResumeHandedOff(),
    ],
)
async def test_the_sync_branch_of_a_tool_that_asks_hands_back_the_question_the_job_stopped_on(
    bind_pool: Callable[[Any], None], stub_app: StubApp, signal: ParkSignal
) -> None:
    bind_pool(_StoredResultArq(_stored(signal)))
    assert await _waits(stub_app)[_SYNC_BRANCH]() == signal


async def test_the_sync_branch_hands_back_a_run_s_settled_end_as_the_end_it_is(
    bind_pool: Callable[[Any], None], stub_app: StubApp
) -> None:
    end = RunEnd(run_delivery_id="run-1", result={"answer": 42})
    bind_pool(_StoredResultArq(_stored(end)))
    assert await _waits(stub_app)[_SYNC_BRANCH]() == end


async def test_a_result_shaped_like_a_question_stays_the_tool_s_own_result(
    bind_pool: Callable[[Any], None], stub_app: StubApp
) -> None:
    record = SuspendedInteraction(interaction_id="i-1").model_dump(mode="json")
    bind_pool(_StoredResultArq(_stored({**record, "typed_end": "SuspendedInteraction"})))
    assert await _waits(stub_app)[_SYNC_BRANCH]() == {**record, "typed_end": "SuspendedInteraction"}
