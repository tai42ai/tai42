"""What RQ shows of a dispatched tool's job: its description, the worker's log lines and the running-task entry."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from rq.job import Job
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord
from tai42_contract.secrets import SECRET_PLACEHOLDER, SecretText
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RETRY_ARG,
    SCHEDULE_TARGET_KIND_ARG,
    WAITING_RUN_ARG,
)

from tai42_backend_rq import schedule_store, task_door
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.schedule_store import RqScheduleStore
from tai42_backend_rq.schedules import scheduler_for
from tai42_backend_rq.settings import rq_settings
from tai42_backend_rq.task_door import RqTaskDoor
from tai42_backend_rq.worker_pools import CustomRQSimpleWorker

from .conftest import SCHEDULE_OWNERSHIP, backend_tools

tools = backend_tools()

_SECRET = "s3cr3t-value"
_ARGUMENTS = {"name": "A", "value": _SECRET}
_JOB_KWARGS = {rq_settings().tool_name_arg: "store", **_ARGUMENTS}
_DESCRIPTION = (
    "tai42_backend_rq.tasks.tool_execution"
    f"({rq_settings().tool_name_arg}='store', name='A', value='{SECRET_PLACEHOLDER}')"
)
_SCHEDULE = "nightly"
_SCHEDULE_DESCRIPTION = (
    "tai42_backend_rq.tasks.tool_execution"
    f"({SCHEDULE_DOOR_ARG}='{_SCHEDULE}', {SCHEDULE_RETRY_ARG}='never_reached',"
    f" {SCHEDULE_TARGET_KIND_ARG}='tool', {rq_settings().tool_name_arg}='store',"
    f" name='A', value='{SECRET_PLACEHOLDER}')"
)


def store(name: str, value: SecretText) -> None:
    """A tool that takes a secret."""


def note(name: str, value: str) -> None:
    """A tool that takes none."""


@pytest.fixture(autouse=True)
def _held_tools(app: Any) -> None:
    app.tools.hold(store, note)


@pytest.fixture
def conn(rq_server: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """One in-memory Redis behind the task door, the schedule store and the inspection."""
    for module in (task_door, schedule_store):
        monkeypatch.setattr(module, "client_ctx", client_ctx_yielding(rq_server))
    return rq_server


def _work(conn: Any) -> None:
    queue = TaskBudgetQueue(rq_settings().queue_name, connection=conn)
    CustomRQSimpleWorker([queue], connection=conn, report_progress=lambda **_: None).work(burst=True)


def _record() -> ScheduleRecord:
    return ScheduleRecord(
        name=_SCHEDULE,
        target_kind="tool",
        target_name="store",
        args=[],
        kwargs={SCHEDULE_RETRY_ARG: "never_reached", **_ARGUMENTS},
        cadence=IntervalCadence(every=3600),
        paused=False,
        ownership=SCHEDULE_OWNERSHIP,
    )


def _queued(conn: Any) -> list[Job]:
    queue = TaskBudgetQueue(rq_settings().queue_name, connection=conn)
    return [Job.fetch(job_id, connection=conn) for job_id in queue.job_ids]


@pytest.mark.parametrize(
    "options", [{}, {"countdown": 5.0}, {"eta": datetime(2030, 1, 1, tzinfo=UTC)}], ids=["now", "countdown", "eta"]
)
async def test_a_job_s_description_holds_the_placeholder_and_the_job_its_arguments(
    conn: Any, options: dict[str, Any]
) -> None:
    job = await RqTaskDoor().submit((), dict(_JOB_KWARGS), options, None)

    stored = Job.fetch(job.id, connection=conn)
    assert stored.description == _DESCRIPTION
    assert stored.kwargs == _JOB_KWARGS


async def test_a_job_s_description_holds_the_placeholder_for_the_run_that_waits(conn: Any) -> None:
    kwargs = {rq_settings().tool_name_arg: "note", WAITING_RUN_ARG: {"run_input": {"value": _SECRET}}}

    job = await RqTaskDoor().submit((), dict(kwargs), {}, None)

    stored = Job.fetch(job.id, connection=conn)
    assert stored.kwargs == kwargs
    assert stored.description == (
        "tai42_backend_rq.tasks.tool_execution"
        f"({WAITING_RUN_ARG}='{SECRET_PLACEHOLDER}', {rq_settings().tool_name_arg}='note')"
    )


async def test_a_job_with_no_marked_argument_is_described_as_rq_describes_it(conn: Any) -> None:
    kwargs = {rq_settings().tool_name_arg: "note", "name": "A", "value": "plain"}

    job = await RqTaskDoor().submit((1,), kwargs, {}, None)

    stored = Job.fetch(job.id, connection=conn)
    assert stored.description == stored.get_call_string()


async def test_the_worker_s_log_and_the_running_task_show_the_placeholder_and_the_tool_gets_the_value(
    app: Any, conn: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    listed: list[Any] = []

    async def lists_itself(key: str, arguments: dict[str, Any]) -> None:
        listed.append(await tools.backend_active_tasks())

    monkeypatch.setattr(app.tools, "reply", lists_itself)
    job = await RqTaskDoor().submit((), dict(_JOB_KWARGS), {}, None)

    with caplog.at_level(logging.INFO, logger="rq.worker"):
        await asyncio.to_thread(_work, conn)

    assert app.tools.run_calls == [("store", _ARGUMENTS)]
    ((entry,),) = [list(entries) for entries in listed[0].values()]
    assert (entry["id"], entry["description"]) == (job.id, _DESCRIPTION)
    assert len([record for record in caplog.records if _DESCRIPTION in record.getMessage()]) == 2
    assert _SECRET not in caplog.text


async def test_a_schedule_and_each_of_its_fires_are_described_with_the_placeholder(app: Any, conn: Any) -> None:
    await RqScheduleStore().write(_record())
    scheduler = scheduler_for(conn)
    schedule = Job.fetch(_SCHEDULE, connection=conn)
    assert schedule.description == _SCHEDULE_DESCRIPTION
    assert schedule.kwargs["value"] == _SECRET

    assert await RqScheduleStore().run_now(_SCHEDULE)
    conn.zadd(scheduler.scheduled_jobs_key, {_SCHEDULE: 1.0})
    scheduler.enqueue_job(schedule)

    fires = _queued(conn)
    assert [fire.description for fire in fires] == [_SCHEDULE_DESCRIPTION] * 2
    assert [fire.kwargs["value"] for fire in fires] == [_SECRET] * 2


async def test_a_schedule_written_before_its_tool_is_held_fires_with_its_arguments_and_shows_none(
    app: Any, conn: Any, caplog: pytest.LogCaptureFixture
) -> None:
    app.tools.held.clear()
    await RqScheduleStore().write(_record())
    app.tools.hold(store)
    scheduler = scheduler_for(conn)
    conn.zadd(scheduler.scheduled_jobs_key, {_SCHEDULE: 1.0})
    scheduler.enqueue_job(Job.fetch(_SCHEDULE, connection=conn))

    with caplog.at_level(logging.INFO, logger="rq.worker"):
        await asyncio.to_thread(_work, conn)

    assert app.tools.run_calls == [("store", _ARGUMENTS)]
    shown = _SCHEDULE_DESCRIPTION.replace("name='A'", f"name='{SECRET_PLACEHOLDER}'")
    assert len([record for record in caplog.records if shown in record.getMessage()]) == 2
    assert _SECRET not in caplog.text


@pytest.mark.parametrize(
    "cadence", [IntervalCadence(every=60), CrontabCadence(minute="30", hour="6")], ids=["interval", "crontab"]
)
async def test_a_schedule_s_new_cadence_keeps_its_description(
    conn: Any, cadence: IntervalCadence | CrontabCadence
) -> None:
    await RqScheduleStore().write(_record())

    assert await RqScheduleStore().update(_SCHEDULE, cadence=cadence, next_run_at_ts=None)

    schedule = Job.fetch(_SCHEDULE, connection=conn)
    assert schedule.description == _SCHEDULE_DESCRIPTION
    assert schedule.kwargs["value"] == _SECRET
