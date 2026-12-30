"""The rq schedule store: a record written as an rq-scheduler job firing ``tool_execution``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import redis as redis_py
from redis.client import Pipeline
from rq.job import Job
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleRecord,
    ScheduleRowError,
)
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
    SCHEDULE_TARGET_KIND_ARG,
)

from tai42_backend_rq import schedule_store
from tai42_backend_rq import schedules as schedules_module
from tai42_backend_rq.queue import TaskBudgetQueue
from tai42_backend_rq.settings import RqSettings, rq_settings
from tai42_backend_rq.tasks import tool_execution

from .conftest import (
    SCHEDULE_OWNERSHIP,
    SCHEDULE_OWNERSHIP_JSON,
    FakeScheduledJob,
    FakeSyncRedis,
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
        connection: Any, norm: Any, func: Any, args: Any, kwargs: Any, name: Any, *, description: Any, extra_meta: Any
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
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(FakeSyncRedis()))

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


# --- an act on a schedule another act changes meanwhile ------------------------


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An in-memory Redis behind the store, under the real rq scheduler."""
    import fakeredis

    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(redis))
    return redis


def _before_the_first(
    monkeypatch: pytest.MonkeyPatch, commands: set[str], act: Callable[[], None]
) -> Callable[[], bool]:
    """Land ``act`` just before Redis first runs one of ``commands``, alone or in a transaction; whether it landed."""
    landed = False
    alone, batch = redis_py.Redis.execute_command, Pipeline.execute
    at_once = Pipeline.immediate_execute_command

    def land(names: set[Any]) -> None:
        nonlocal landed
        if not landed and commands & names:
            landed = True
            act()

    def execute_command(self: Any, *args: Any, **options: Any) -> Any:
        land({args[0]})
        return alone(self, *args, **options)

    def immediate_execute_command(self: Any, *args: Any, **options: Any) -> Any:
        land({args[0]})
        return at_once(self, *args, **options)

    def execute(self: Any, raise_on_error: bool = True) -> Any:
        land({args[0] for args, _ in self.command_stack})
        return batch(self, raise_on_error)

    monkeypatch.setattr(redis_py.Redis, "execute_command", execute_command)
    monkeypatch.setattr(Pipeline, "immediate_execute_command", immediate_execute_command)
    monkeypatch.setattr(Pipeline, "execute", execute)
    return lambda: landed


def _keyed(**fields: Any) -> OwnedSchedule:
    return OwnedSchedule(owner="deployment", **fields)


_EDITS: list[Any] = [
    pytest.param(lambda store: store.update("nightly", cadence=_HOURLY, next_run_at_ts=None), id="cadence"),
    pytest.param(lambda store: store.update("nightly", cadence=None, next_run_at_ts=2_000_000_000.0), id="next-run"),
    pytest.param(lambda store: store.set_ownership("nightly", _keyed(enabled=False)), id="ownership"),
    pytest.param(lambda store: store.set_fire_error("nightly", _REFUSAL), id="fire-error"),
    pytest.param(lambda store: store.set_fire_outcome("nightly", _REFUSAL, read=None), id="fire-outcome"),
]


@pytest.mark.parametrize("edit", _EDITS)
async def test_an_edit_of_a_schedule_deleted_while_it_is_made_is_told_it_is_gone_and_stores_nothing(
    server: Any, monkeypatch: pytest.MonkeyPatch, edit: Callable[[Any], Awaitable[bool]]
) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    settings = rq_settings()

    def deleted() -> None:
        with server.pipeline() as pipe:
            pipe.zrem(settings.rq_scheduler_zset, "nightly")
            pipe.delete(settings.rq_job_key("nightly"))
            pipe.execute()

    landed = _before_the_first(monkeypatch, {"HSET", "ZADD"}, deleted)

    assert await edit(store) is False
    assert landed()
    assert server.keys("*") == []
    assert await store.read_all() == []


# rq-scheduler 0.14.0 reads a zset score through the deprecated ``datetime.utcfromtimestamp``.
@pytest.mark.filterwarnings("ignore:datetime.datetime.utcfromtimestamp:DeprecationWarning")
async def test_an_edit_is_made_on_the_schedule_as_it_stands_when_it_lands(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())

    def shared() -> None:
        job = Job.fetch("nightly", connection=server)
        job.meta["ownership"] = _keyed(visibility="shared", shared_with="*").stored_ownership().model_dump_json()
        job.save_meta()

    landed = _before_the_first(monkeypatch, {"ZADD"}, shared)

    assert await store.update("nightly", cadence=IntervalCadence(every=60), next_run_at_ts=None) is True
    assert landed()
    (stored,) = await store.read_all()
    assert (stored.cadence, stored.ownership.shared_with) == (IntervalCadence(every=60), "*")


async def test_a_delete_leaves_nothing_of_a_schedule_written_while_it_is_made(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    settings = rq_settings()

    def written_again() -> None:
        server.zadd(settings.rq_scheduler_zset, {"nightly": 2_000_000_000.0})

    landed = _before_the_first(monkeypatch, {"DEL"}, written_again)

    assert await store.delete("nightly") is True
    assert landed()
    assert server.keys("*") == []


async def test_a_next_run_alone_moves_the_schedule_s_own(server: Any) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    assert await store.update("nightly", cadence=None, next_run_at_ts=2_000_000_000.9) is True
    stored = await store.read("nightly")
    assert stored is not None
    assert (stored.cadence, stored.next_run_at_ts) == (_HOURLY, 2_000_000_000.0)


async def test_set_ownership_writes_the_fields_and_the_key_pair_and_keeps_the_rest(server: Any) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    assert await store.set_fire_error("nightly", _REFUSAL) is True
    before = await store.read("nightly")
    assert before is not None

    keyed = _keyed(runs_as="key-1", runs_as_fingerprint="fp-1", visibility="shared", shared_with=["bob"])
    assert await store.set_ownership("nightly", keyed) is True
    after = await store.read("nightly")
    assert after == before.model_copy(
        update={
            "ownership": keyed.stored_ownership(),
            "kwargs": {**before.kwargs, SCHEDULE_RUNS_AS_ARG: "key-1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"},
        }
    )

    assert await store.set_ownership("nightly", _keyed()) is True
    assert await store.read("nightly") == before
    assert await store.set_ownership("gone", _keyed()) is False


# --- a fire's outcome ----------------------------------------------------------

_FAILED = ScheduleRowError(message="the target is down", at_iso="2026-02-03T00:00:00+00:00")
_OLDER = ScheduleRowError(message="older", at_iso="2026-01-01T00:00:00+00:00")
_AT_ONCE = ScheduleRowError(message="written at the read's moment", at_iso=_REFUSAL.at_iso)
_NEWER = ScheduleRowError(message="newer", at_iso="2026-02-02T00:00:00+00:00")


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
@pytest.mark.parametrize("held", [None, _REFUSAL, _OLDER], ids=["cleared", "as-read", "older"])
async def test_a_fire_s_outcome_replaces_an_error_not_written_since_the_fire_s_read(
    server: Any, held: ScheduleRowError | None, outcome: ScheduleRowError | None
) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    await store.set_fire_error("nightly", held)

    assert await store.set_fire_outcome("nightly", outcome, read=_REFUSAL) is True
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == outcome


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
@pytest.mark.parametrize(
    ("held", "read"),
    [(_NEWER, _REFUSAL), (_AT_ONCE, _REFUSAL), (_REFUSAL, None)],
    ids=["newer", "at-once", "none-read"],
)
async def test_an_error_written_since_the_fire_s_read_stands_over_its_outcome(
    server: Any, held: ScheduleRowError, read: ScheduleRowError | None, outcome: ScheduleRowError | None
) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    await store.set_fire_error("nightly", held)

    assert await store.set_fire_outcome("nightly", outcome, read=read) is True
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == held


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
async def test_a_fire_s_outcome_of_a_schedule_not_stored_writes_nothing(
    server: Any, outcome: ScheduleRowError | None
) -> None:
    assert await schedule_store.RqScheduleStore().set_fire_outcome("gone", outcome, read=None) is False
    assert server.keys("*") == []


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
async def test_an_error_written_while_a_fire_s_outcome_is_stored_stands(
    server: Any, monkeypatch: pytest.MonkeyPatch, outcome: ScheduleRowError | None
) -> None:
    store = schedule_store.RqScheduleStore()
    await store.write(_record())
    await store.set_fire_error("nightly", _REFUSAL)
    key = rq_settings().rq_job_key("nightly")
    landed = _before_the_first(
        monkeypatch, {"HSET", "HDEL"}, lambda: server.hset(key, "fire_error", _NEWER.model_dump_json())
    )

    assert await store.set_fire_outcome("nightly", outcome, read=_REFUSAL) is True
    assert landed()
    stored = await store.read("nightly")
    assert stored is not None
    assert stored.error == _NEWER
