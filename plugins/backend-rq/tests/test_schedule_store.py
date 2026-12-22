"""The rq schedule store: a record written as an rq-scheduler job firing ``tool_execution``."""

from __future__ import annotations

from typing import Any

import pytest
from rq.job import Job
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord, ScheduleRowError
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_ARG, SCHEDULE_TARGET_KIND_ARG

from tai42_backend_rq import schedule_store
from tai42_backend_rq import schedules as schedules_module
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.settings import RqSettings, rq_settings
from tai42_backend_rq.tasks import tool_execution

from .conftest import (
    SCHEDULE_OWNERSHIP,
    SCHEDULE_OWNERSHIP_JSON,
    FakeScheduledJob,
    _make_stateful_scheduler,
    scheduler_factory,
)

_HOURLY = IntervalCadence(every=3600)


def _record(*, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name="nightly",
        target_kind="tool",
        target_name="sample_tool",
        args=[1],
        kwargs={"x": 7},
        cadence=_HOURLY,
        paused=paused,
        ownership=SCHEDULE_OWNERSHIP,
    )


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def fake_apply(
        connection: Any, norm: Any, func: Any, args: Any, kwargs: Any, name: Any, *, extra_meta: Any
    ) -> None:
        calls.append((norm, func, args, kwargs, name))
        assert extra_meta == {"ownership": SCHEDULE_OWNERSHIP_JSON}

    monkeypatch.setattr(schedule_store, "apply_normalized_schedule", fake_apply)
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(object()))
    return calls


@pytest.mark.parametrize(
    ("cadence", "reason"),
    [
        (IntervalCadence(every=60, relative=True), "relative interval schedules"),
        (IntervalCadence(every=1.5), "whole seconds"),
        (CrontabCadence.model_validate({"expression": "61 * * * *"}), "out of range"),
        (CrontabCadence.model_validate({"expression": "0 0 31 2 *"}), "failed to find next date"),
    ],
    ids=["relative", "fractional", "invalid", "matches-no-time"],
)
def test_the_store_refuses_a_cadence_rq_cannot_fire(cadence: IntervalCadence | CrontabCadence, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        schedule_store.RqScheduleStore().check_cadence(cadence)


@pytest.mark.parametrize(
    "cadence", [IntervalCadence(every=60), CrontabCadence.model_validate({"expression": "0 9 * * 1"})]
)
def test_the_store_takes_a_cadence_rq_fires(cadence: IntervalCadence | CrontabCadence) -> None:
    schedule_store.RqScheduleStore().check_cadence(cadence)


@pytest.mark.parametrize("name", ["my schedule", "nightly.report", "team:nightly", "reports/nightly", ""])
def test_the_store_refuses_a_name_rq_takes_as_no_job_s_id(name: str) -> None:
    with pytest.raises(ValueError, match=r"^a name holds only letters, numbers, underscores and dashes$"):
        schedule_store.RqScheduleStore().check_name(name)


def test_the_store_takes_a_name_rq_takes_as_a_job_s_id() -> None:
    schedule_store.RqScheduleStore().check_name("Nightly_report-2")


async def test_write_schedules_tool_execution_naming_the_tool(
    applied: list[tuple[Any, ...]],
) -> None:
    await schedule_store.RqScheduleStore().write(_record())

    [(norm, func, args, kwargs, name)] = applied
    assert norm == _HOURLY
    assert func is tool_execution
    assert args == [1]
    assert name == "nightly"
    # The fired job dispatches back onto the record's tool by name.
    assert kwargs == {
        "x": 7,
        SCHEDULE_DOOR_ARG: "nightly",
        SCHEDULE_TARGET_KIND_ARG: "tool",
        rq_settings().tool_name_arg: "sample_tool",
    }


async def test_write_refuses_a_paused_record(applied: list[tuple[Any, ...]]) -> None:
    with pytest.raises(ValueError, match="'nightly' has paused=True; the rq backend holds no paused schedule"):
        await schedule_store.RqScheduleStore().write(_record(paused=True))
    assert applied == []


async def test_write_binds_the_settings_queue_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """The schedule's job names the ``queue_name`` setting's queue, so a schedule
    fires onto the same per-stack queue the worker consumes."""
    import fakeredis

    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(redis))
    monkeypatch.setattr(schedules_module, "rq_settings", lambda: RqSettings(queue_name="tai42_e2e_abc123:default"))

    await schedule_store.RqScheduleStore().write(_record())

    job = Job.fetch("nightly", connection=redis)
    assert job.origin == "tai42_e2e_abc123:default"
    assert isinstance(schedules_module.scheduler_for(redis).get_queue_for_job(job), TaskBudgetQueue)


async def test_an_update_of_a_schedule_gone_meanwhile_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduler no longer holds the job: the update answers ``False`` and writes nothing."""
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler({})))
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(object()))

    assert await schedule_store.RqScheduleStore().update("gone", cadence=_HOURLY, next_run_at_ts=None) is False


_REFUSAL = ScheduleRowError(
    message="the schedule door's identity cannot be bound: it names no key", at_iso="2026-02-01T00:00:00+00:00"
)


@pytest.fixture
def stored_schedule(monkeypatch: pytest.MonkeyPatch) -> Any:
    """One stored ``nightly`` schedule: its job in the fake scheduler, its member and job hash in fakeredis."""
    import fakeredis

    redis = fakeredis.FakeRedis()
    settings = rq_settings()
    jobs = {
        "nightly": FakeScheduledJob(
            "nightly", kwargs={"x": 7}, meta={"interval": 3600, "ownership": SCHEDULE_OWNERSHIP_JSON}
        )
    }
    redis.zadd(settings.rq_scheduler_zset, {"nightly": 1000.0})
    redis.hset(settings.rq_job_key("nightly"), "status", "scheduled")
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(redis))
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler(jobs)))
    return redis


async def test_a_refused_fire_is_the_row_error_until_a_fire_clears_it(stored_schedule: Any) -> None:
    store = schedule_store.RqScheduleStore()

    assert await store.set_fire_error("nightly", _REFUSAL) is True
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == _REFUSAL
    (listed,) = await store.read_all()
    assert listed.error == _REFUSAL

    assert await store.set_fire_error("nightly", None) is True
    cleared = await store.read("nightly")
    assert cleared is not None
    assert cleared.error is None


async def test_a_fire_error_of_a_schedule_not_stored_writes_nothing(stored_schedule: Any) -> None:
    store = schedule_store.RqScheduleStore()
    assert await store.set_fire_error("gone", _REFUSAL) is False
    assert await store.set_fire_error("gone", None) is False
    assert not stored_schedule.exists(rq_settings().rq_job_key("gone"))


# rq-scheduler 0.14.0 reads a zset score through the deprecated ``datetime.utcfromtimestamp``.
@pytest.mark.filterwarnings("ignore:datetime.datetime.utcfromtimestamp:DeprecationWarning")
async def test_the_listing_of_a_written_schedule_reads_the_real_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    """rq-scheduler's ``get_jobs`` is a one-pass iterator: the listing still reads every stored schedule."""
    import fakeredis

    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(fakeredis.FakeRedis()))
    store = schedule_store.RqScheduleStore()
    await store.write(_record())

    (listed,) = await store.read_all()
    assert listed.name == "nightly"
    assert listed.cadence == _HOURLY
    assert listed.kwargs[rq_settings().tool_name_arg] == "sample_tool"
    assert listed.error is None
    assert listed.next_run_at_ts is not None
