"""A dispatched job's run: detached (no live caller), bounded (the job budget) and admitted, only inside the scope.

The job body runs the job's tool inside that scope, under the backend's job budget (``task_timeout``).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.tools import note_person_waited

from tai42_kit.backend.job_run import dispatched_job, run_dispatched_tool
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.backend.testing import RecordingWorkerTools
from tai42_kit.time_testing import in_virtual_time
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import run_bound

from .job_fakes import FakeJobInteractions


class _AdmissionLog:
    """The app's job-admission door, noting every entry and exit and the marks set at entry."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.marks_at_entry: list[tuple[bool, bool]] = []

    @contextmanager
    def admitted_job(self) -> Iterator[None]:
        self.events.append("enter")
        self.marks_at_entry.append((in_detached_run(), run_bound() is not None))
        try:
            yield
        finally:
            self.events.append("exit")


@pytest.fixture
def admissions() -> Iterator[_AdmissionLog]:
    log = _AdmissionLog()
    with tai42_app.bound(SimpleNamespace(lifecycle=log)):
        yield log


async def test_a_dispatched_job_is_detached_bounded_by_its_budget_and_admitted(admissions: _AdmissionLog) -> None:
    assert (in_detached_run(), run_bound()) == (False, None)
    async with dispatched_job(budget=120):
        bound = run_bound()
        assert bound is not None
        assert 119 < bound.seconds_left() <= 120
        assert in_detached_run() is True
        assert admissions.events == ["enter"]
    assert (in_detached_run(), run_bound()) == (False, None)
    assert admissions.events == ["enter", "exit"]
    assert admissions.marks_at_entry == [(True, True)]


async def test_the_work_a_job_owes_at_its_exit_runs_after_its_admission_ended(admissions: _AdmissionLog) -> None:
    seen: list[tuple[list[str], bool]] = []

    async def owed() -> None:
        seen.append((list(admissions.events), in_detached_run()))

    async with dispatched_job(budget=120):
        bound = run_bound()
        assert bound is not None
        bound.once_ended(owed)

    assert seen == [(["enter", "exit"], True)]


async def test_every_mark_is_reset_and_the_admission_ended_when_the_job_raises(admissions: _AdmissionLog) -> None:
    with pytest.raises(RuntimeError):
        async with dispatched_job(budget=120):
            raise RuntimeError("boom")
    assert (in_detached_run(), run_bound()) == (False, None)
    assert admissions.events == ["enter", "exit"]


@in_virtual_time
async def test_a_job_past_its_cut_fails_ahead_of_its_budget(admissions: _AdmissionLog) -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="the run exceeded its 2s time budget"):
        async with dispatched_job(budget=2):
            await asyncio.sleep(30)
    # Cut half of the short budget ahead of its end, so a backend's own limit never comes first.
    assert 1 <= time.monotonic() - started < 2
    assert (in_detached_run(), run_bound()) == (False, None)
    assert admissions.events == ["enter", "exit"]


async def test_a_job_that_handles_its_cut_fails_with_its_own_error(admissions: _AdmissionLog) -> None:
    async def run() -> None:
        async with dispatched_job(budget=0.4):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise RuntimeError("the job's own failure") from None

    with pytest.raises(RuntimeError, match="the job's own failure"):
        await run()
    assert (in_detached_run(), run_bound()) == (False, None)
    assert admissions.events == ["enter", "exit"]


class _ToolRuns:
    """The app's tool runner, noting each run and the marks and admission it ran under."""

    def __init__(self, admissions: _AdmissionLog) -> None:
        self.admissions = admissions
        self.runs: list[tuple[str, dict[str, Any]]] = []
        self.seen: list[tuple[bool, float | None, list[str]]] = []

    async def run_tool(
        self,
        name: str,
        kwargs: dict[str, Any],
        *,
        offload_sync: bool,
        raise_failed_result: bool = False,
        retry: Any = None,
    ) -> str:
        assert offload_sync is True
        self.runs.append((name, dict(kwargs)))
        bound = run_bound()
        seconds = None if bound is None else round(bound.seconds_left())
        self.seen.append((in_detached_run(), seconds, list(self.admissions.events)))
        return f"ran {name}"


@pytest.fixture
def tool_runs() -> Iterator[_ToolRuns]:
    log = _AdmissionLog()
    runs = _ToolRuns(log)
    with tai42_app.bound(SimpleNamespace(lifecycle=log, tools=runs, interactions=FakeJobInteractions())):
        yield runs


_TOOL_NAME_ARG = "job_tool"
_SETTINGS = BackendDispatchSettings(tool_name_arg=_TOOL_NAME_ARG, task_timeout=90)


async def test_the_job_body_runs_the_named_tool_in_the_dispatched_scope(tool_runs: _ToolRuns) -> None:
    kwargs = {_TOOL_NAME_ARG: "echo", "text": "hi"}
    assert await run_dispatched_tool(kwargs, job_id="job-1", settings=_SETTINGS) == "ran echo"
    assert tool_runs.runs == [("echo", {"text": "hi"})]
    # The tool ran under the settings' job budget.
    assert tool_runs.seen == [(True, 90, ["enter"])]
    assert tool_runs.admissions.events == ["enter", "exit"]
    assert (in_detached_run(), run_bound()) == (False, None)


class _WaitedStore(FakeJobInteractions):
    """The facet whose note of a wait takes ``seconds`` to write, or fails with ``error``."""

    def __init__(self, *, seconds: float = 0, error: Exception | None = None) -> None:
        super().__init__()
        self.seconds = seconds
        self.error = error

    async def note_waited_under(self, key: str, *, for_seconds: int) -> None:
        await asyncio.sleep(self.seconds)
        if self.error is not None:
            raise self.error
        await super().note_waited_under(key, for_seconds=for_seconds)


@contextmanager
def _worker_of(tool: Callable[[], Awaitable[Any]], interactions: FakeJobInteractions) -> Iterator[None]:
    """Bind a worker's app whose every job runs ``tool``."""
    tools = RecordingWorkerTools()
    tools.reply = lambda _name, _kwargs: tool()
    with tai42_app.bound(SimpleNamespace(lifecycle=_AdmissionLog(), tools=tools, interactions=interactions)):
        yield


async def _run_job(job_id: str, settings: BackendDispatchSettings = _SETTINGS) -> Any:
    return await run_dispatched_tool({_TOOL_NAME_ARG: "waits"}, job_id=job_id, settings=settings)


@pytest.mark.parametrize("failure", [None, RuntimeError("the tool failed")], ids=["answered", "failed"])
@in_virtual_time
async def test_a_job_s_wait_for_a_person_is_noted_by_its_id_before_it_waits(failure: Exception | None) -> None:
    async def tool() -> str:
        await note_person_waited()
        # Twice the budget the call waits for the job.
        assert interactions.waited_keys == {"job:job-1": 180}
        if failure is not None:
            raise failure
        return "answered"

    interactions = _WaitedStore(seconds=5)
    with _worker_of(tool, interactions):
        if failure is None:
            assert await _run_job("job-1") == "answered"
        else:
            with pytest.raises(RuntimeError) as raised:
                await _run_job("job-1")
            assert raised.value is failure


async def test_a_job_that_waited_for_nobody_notes_nothing() -> None:
    async def tool() -> None:
        return None

    interactions = _WaitedStore()
    with _worker_of(tool, interactions):
        await _run_job("job-1")
    assert interactions.waited_keys == {}


@in_virtual_time
async def test_a_job_cut_at_its_limit_as_its_wait_is_noted_ends_once_the_note_is_written() -> None:
    async def tool() -> None:
        await asyncio.sleep(0.9)
        await note_person_waited()
        waited.append("waited")

    waited: list[str] = []
    interactions = _WaitedStore(seconds=0.5)
    started = time.monotonic()
    with _worker_of(tool, interactions), pytest.raises(TimeoutError, match="the run exceeded its 2s time budget"):
        await _run_job("job-1", BackendDispatchSettings(tool_name_arg=_TOOL_NAME_ARG, task_timeout=2))
    assert (interactions.waited_keys, waited) == ({"job:job-1": 4}, [])
    # Cut at 1 s, the note written at 1.4 s.
    assert 1.4 <= time.monotonic() - started < 2


async def test_a_job_whose_wait_for_a_person_cannot_be_noted_fails_as_the_wait_begins() -> None:
    unwritten = ConnectionError("the store gave no reply")
    waited: list[str] = []

    async def tool() -> None:
        await note_person_waited()
        waited.append("waited")

    with _worker_of(tool, _WaitedStore(error=unwritten)), pytest.raises(ConnectionError) as raised:
        await _run_job("job-1")
    assert raised.value is unwritten
    assert waited == []


async def test_a_job_without_its_tool_name_raises_before_any_run(tool_runs: _ToolRuns) -> None:
    kwargs: dict[str, Any] = {"text": "hi"}
    with pytest.raises(KeyError, match=_TOOL_NAME_ARG):
        await run_dispatched_tool(kwargs, job_id="job-1", settings=_SETTINGS)
    assert tool_runs.runs == []
    assert tool_runs.admissions.events == []
