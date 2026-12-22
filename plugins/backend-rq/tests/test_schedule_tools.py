"""The RQ schedule tools over the rq-scheduler store: delete, exists, list, get, run now, and
the update edits.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from croniter import CroniterBadCronError, CroniterBadDateError
from tai42_contract.backend import UnsupportedScheduleError
from tai42_kit.utils.schedule_subject import SCHEDULE_TARGET_KIND_ARG

from tai42_backend_rq import schedule_store
from tai42_backend_rq.schedules import ScheduleEntry
from tai42_backend_rq.settings import rq_settings

from .conftest import (
    SCHEDULE_OWNERSHIP_JSON,
    SCHEDULE_OWNERSHIP_ROW,
    FakeScheduledJob,
    FakeSyncRedis,
    _make_stateful_scheduler,
    _patch_redis,
    backend_tools,
    bind_stored_schedules,
    echo_schedule_job,
    scheduler_factory,
)

tools = backend_tools()
_TOOL_ARG = rq_settings().tool_name_arg


def _orphan_member_scheduler(enqueued: list[FakeScheduledJob] | None = None) -> type:
    """A scheduler whose zset holds every name while no job is stored behind any of them."""

    class OrphanMember(_make_stateful_scheduler({}, enqueued=enqueued)):
        def __contains__(self, item):
            return True

    return OrphanMember


async def test_delete_schedule(monkeypatch):
    settings = rq_settings()
    redis = FakeSyncRedis(
        kv={settings.rq_job_key("sched-1"): "1"},
        zsets={settings.rq_scheduler_zset: {"sched-1": 1.0}},
    )
    _patch_redis(monkeypatch, redis)
    stored = {"sched-1": FakeScheduledJob(kwargs={SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "t"})}
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler(stored)))

    assert await tools.backend_delete_schedule("sched-1") == {"status": "deleted", "name": "sched-1"}
    assert redis.kv == {}
    assert redis.zsets[settings.rq_scheduler_zset] == {}
    assert await tools.backend_delete_schedule("sched-1") == {"status": "not_found", "name": "sched-1"}


async def test_schedule_exists(monkeypatch):
    settings = rq_settings()
    redis = FakeSyncRedis(zsets={settings.rq_scheduler_zset: {"sched-1": 1.0}})
    _patch_redis(monkeypatch, redis)
    stored = {"sched-1": FakeScheduledJob(kwargs={SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "t"})}
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler(stored)))

    assert await tools.backend_schedule_exists("sched-1") is True
    assert await tools.backend_schedule_exists("other") is False


async def test_the_store_never_holds_a_paused_schedule():
    store = schedule_store.RqScheduleStore()
    assert store.holds_paused is False
    with pytest.raises(NotImplementedError, match="backend 'rq' does not support a paused schedule"):
        await store.set_paused("sched-1", True)


async def test_list_schedules_reports_next_run(monkeypatch):
    next_run = datetime(2030, 1, 2, 3, 4, 5)  # naive UTC, as the scheduler returns

    class FakeScheduler:
        def __init__(self, queue_name=None, connection=None):
            pass

        def get_jobs(self, with_times=False):
            assert with_times is True
            return iter(
                [
                    (
                        FakeScheduledJob(
                            "sched-1",
                            meta={"interval": 60.0, "ownership": SCHEDULE_OWNERSHIP_JSON},
                            kwargs={SCHEDULE_TARGET_KIND_ARG: "tool", rq_settings().tool_name_arg: "echo", "x": 1},
                        ),
                        next_run,
                    )
                ]
            )

    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(FakeScheduler))
    _patch_redis(monkeypatch, FakeSyncRedis())

    [row] = await tools.backend_list_schedules()
    assert row["name"] == "sched-1"
    # RQ has no paused-schedule state, so a listed schedule is never paused.
    assert row["paused"] is False
    # A typed ``ScheduleListRow``: the fired tool and the cadence, never the job's kwargs or meta.
    assert (row["target_kind"], row["target_name"]) == ("tool", "echo")
    assert row["cadence"] == {"kind": "interval", "every": 60.0, "relative": False}
    assert set(row) == {
        "name",
        "target_kind",
        "target_name",
        "cadence",
        "paused",
        "next_run_at_ts",
        "next_run_at_iso",
        "error",
    } | set(SCHEDULE_OWNERSHIP_ROW)
    assert row["next_run_at_ts"] == next_run.replace(tzinfo=UTC).timestamp()
    assert row["next_run_at_iso"] == next_run.replace(tzinfo=UTC).isoformat()


async def test_get_schedule_not_found_when_absent(monkeypatch):
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler({})))
    _patch_redis(monkeypatch, FakeSyncRedis())

    assert await tools.backend_get_schedule("sched-1") == {"status": "not_found", "name": "sched-1"}


async def test_get_schedule_not_found_when_job_missing(monkeypatch):
    """A genuine ``NoSuchJobError`` maps to a clear ``not_found`` result."""
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_orphan_member_scheduler()))
    _patch_redis(monkeypatch, FakeSyncRedis())

    assert await tools.backend_get_schedule("sched-1") == {"status": "not_found", "name": "sched-1"}


async def test_get_schedule_propagates_real_fetch_failure(monkeypatch):
    """A non-absence failure during fetch must propagate, not be masked."""

    class _FetchFails(_make_stateful_scheduler({"sched-1": FakeScheduledJob()})):
        class job_class:
            @staticmethod
            def fetch(name, connection=None):
                raise RuntimeError("redis exploded")

    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_FetchFails))
    _patch_redis(monkeypatch, FakeSyncRedis())

    with pytest.raises(RuntimeError, match="redis exploded"):
        await tools.backend_get_schedule("sched-1")


async def test_get_schedule_returns_details_on_success(monkeypatch):
    settings = rq_settings()
    stored = {
        "sched-1": FakeScheduledJob(args=[2], kwargs={SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo", "x": 1})
    }
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler(stored)))
    _patch_redis(monkeypatch, FakeSyncRedis(zsets={settings.rq_scheduler_zset: {"sched-1": 500.0}}))

    assert await tools.backend_get_schedule("sched-1") == {
        "name": "sched-1",
        "target_kind": "tool",
        "target_name": "echo",
        "cadence": {"kind": "interval", "every": 60.0, "relative": False},
        "paused": False,
        **SCHEDULE_OWNERSHIP_ROW,
        "next_run_at_ts": 500.0,
        "next_run_at_iso": datetime.fromtimestamp(500.0, tz=UTC).isoformat(),
        "error": None,
        "args": [2],
        "kwargs": {"x": 1},
    }


async def test_get_schedule_cron_definition(monkeypatch):
    stored = {
        "sched-cron": FakeScheduledJob(
            "sched-cron",
            meta={"cron_string": "0 9 * * 1", "ownership": SCHEDULE_OWNERSHIP_JSON},
            kwargs={SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "t"},
        )
    }
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler(stored)))
    _patch_redis(monkeypatch, FakeSyncRedis())

    result = await tools.backend_get_schedule("sched-cron")
    assert result["cadence"] == {
        "kind": "crontab",
        "minute": "0",
        "hour": "9",
        "day_of_month": "*",
        "month_of_year": "*",
        "day_of_week": "1",
    }
    assert result["next_run_at_ts"] is None


async def test_run_schedule_now_runs_the_stored_job_by_hand(monkeypatch):
    """The fetched job is handed to the scheduler's ``run_by_hand``, which queues it and keeps its next run."""
    job = FakeScheduledJob()
    enqueued: list[FakeScheduledJob] = []
    monkeypatch.setattr(
        schedule_store,
        "scheduler_for",
        scheduler_factory(_make_stateful_scheduler({"sched-1": job}, enqueued=enqueued)),
    )
    _patch_redis(monkeypatch, FakeSyncRedis())

    assert await tools.backend_run_schedule_now("sched-1") == {"status": "queued", "name": "sched-1"}
    assert enqueued == [job]


async def test_run_schedule_now_not_found(monkeypatch):
    enqueued: list[FakeScheduledJob] = []
    monkeypatch.setattr(
        schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler({}, enqueued=enqueued))
    )
    _patch_redis(monkeypatch, FakeSyncRedis())

    assert await tools.backend_run_schedule_now("missing") == {"status": "not_found", "name": "missing"}
    assert enqueued == []


async def test_run_schedule_now_of_a_member_whose_job_is_gone_is_not_found(monkeypatch):
    """A zset member whose job hash is gone is no schedule: ``not_found``, nothing enqueued."""
    enqueued: list[FakeScheduledJob] = []
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_orphan_member_scheduler(enqueued)))
    _patch_redis(monkeypatch, FakeSyncRedis())

    assert await tools.backend_run_schedule_now("sched-1") == {"status": "not_found", "name": "sched-1"}
    assert enqueued == []


async def test_update_schedule_not_found(monkeypatch):
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler({})))
    _patch_redis(monkeypatch, FakeSyncRedis())

    assert await tools.backend_update_schedule("missing", new_schedule=30) == {
        "status": "not_found",
        "name": "missing",
    }


async def test_update_schedule_new_interval(monkeypatch):
    store = {"sched-1": echo_schedule_job(kwargs={"a": 1})}
    zset = bind_stored_schedules(monkeypatch, store)

    result = await tools.backend_update_schedule("sched-1", new_schedule=300)
    assert result["status"] == "updated"
    assert result["new_schedule"] == {"kind": "interval", "every": 300.0, "relative": False}
    assert store["sched-1"].meta["interval"] == 300.0
    assert store["sched-1"].kwargs == {SCHEDULE_TARGET_KIND_ARG: "tool", _TOOL_ARG: "echo", "a": 1}
    # The reported next run is read back from the scheduler zset.
    assert result["next_run_at_ts"] == zset["sched-1"]


async def test_update_schedule_switch_to_cron_drops_stale_interval(monkeypatch):
    store = {"sched-1": echo_schedule_job(meta={"interval": 60.0, "keep": 1, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    bind_stored_schedules(monkeypatch, store)

    result = await tools.backend_update_schedule("sched-1", new_schedule="0 9 * * 1")
    assert result["status"] == "updated"
    assert result["new_schedule"]["kind"] == "crontab"
    assert store["sched-1"].meta["cron_string"] == "0 9 * * 1"
    # The replaced kind's meta key is gone (custom meta survives), so the
    # schedule reads back as exactly one kind.
    assert "interval" not in store["sched-1"].meta
    assert store["sched-1"].meta["keep"] == 1
    # The re-created crontab runs first at its next matching time in UTC: a Monday, 09:00.
    first_run = datetime.fromtimestamp(result["next_run_at_ts"], UTC)
    assert (first_run.weekday(), first_run.hour, first_run.minute) == (0, 9, 0)
    assert first_run > datetime.now(UTC)


async def test_update_schedule_next_run_only_moves_time_in_place(monkeypatch):
    store = {"sched-1": echo_schedule_job(meta={"interval": 60.0, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    zset = bind_stored_schedules(monkeypatch, store)
    job_before = store["sched-1"]

    at_ts = datetime(2031, 5, 1, tzinfo=UTC).timestamp()
    result = await tools.backend_update_schedule("sched-1", next_run_at_ts=at_ts)
    assert result["status"] == "updated"
    assert result["next_run_at_ts"] == at_ts
    assert result["next_run_at_iso"] == datetime.fromtimestamp(at_ts, tz=UTC).isoformat()
    # No re-create: the stored job is untouched, only its execution time moved.
    assert store["sched-1"] is job_before
    assert zset["sched-1"] == at_ts

    result = await tools.backend_update_schedule("sched-1", next_run_in_ms=60_000)
    assert result["status"] == "updated"
    assert result["next_run_at_ts"] == zset["sched-1"]


async def test_update_schedule_next_run_applies_to_cron(monkeypatch):
    """A next-run change on a crontab schedule shifts only the next firing —
    in place, without re-creating the job."""
    store = {"sched-1": echo_schedule_job(meta={"cron_string": "0 9 * * 1", "ownership": SCHEDULE_OWNERSHIP_JSON})}
    zset = bind_stored_schedules(monkeypatch, store)

    at_ts = datetime(2031, 5, 1, tzinfo=UTC).timestamp()
    result = await tools.backend_update_schedule("sched-1", next_run_at_ts=at_ts)
    assert result["status"] == "updated"
    assert zset["sched-1"] == at_ts
    assert store["sched-1"].meta == {"cron_string": "0 9 * * 1", "ownership": SCHEDULE_OWNERSHIP_JSON}


async def test_update_schedule_rejects_fractional_interval_keeping_the_old(monkeypatch):
    """An interval the RQ scheduler cannot represent raises BEFORE the old
    entry is replaced, so the prior schedule survives intact."""
    store = {"sched-1": echo_schedule_job(meta={"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    bind_stored_schedules(monkeypatch, store)

    with pytest.raises(UnsupportedScheduleError, match="whole seconds"):
        await tools.backend_update_schedule("sched-1", new_schedule=0.5)
    assert store["sched-1"].meta == {"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON}


async def test_update_schedule_refuses_a_relative_interval_keeping_the_old(monkeypatch):
    store = {"sched-1": echo_schedule_job(meta={"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    bind_stored_schedules(monkeypatch, store)

    with pytest.raises(
        UnsupportedScheduleError, match="the rq backend cannot fire this cadence: relative interval schedules"
    ):
        await tools.backend_update_schedule("sched-1", new_schedule={"kind": "interval", "every": 30, "relative": True})
    assert store["sched-1"].meta == {"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON}


@pytest.mark.parametrize(
    ("cron", "refusal"),
    [("61 * * * *", CroniterBadCronError), ("0 0 31 2 *", CroniterBadDateError)],
    ids=["invalid", "matches-no-time"],
)
@pytest.mark.parametrize("next_run_at_ts", [None, datetime(2031, 5, 1, tzinfo=UTC).timestamp()], ids=["alone", "given"])
async def test_update_schedule_refuses_an_unrepresentable_crontab_keeping_the_old(
    monkeypatch, cron, refusal, next_run_at_ts
):
    store = {"sched-1": echo_schedule_job(meta={"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    zset = bind_stored_schedules(monkeypatch, store)
    before = dict(zset)

    with pytest.raises(UnsupportedScheduleError, match="the rq backend cannot fire this cadence") as refused:
        await tools.backend_update_schedule("sched-1", new_schedule=cron, next_run_at_ts=next_run_at_ts)
    assert isinstance(refused.value.__cause__, refusal)
    assert store["sched-1"].meta == {"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON}
    assert zset == before


async def test_list_schedules_job_without_the_tool_key_raises(monkeypatch):
    stored = {"orphan": FakeScheduledJob("orphan", meta={"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    monkeypatch.setattr(schedule_store, "scheduler_for", scheduler_factory(_make_stateful_scheduler(stored)))
    _patch_redis(monkeypatch, FakeSyncRedis())
    with pytest.raises(ValueError, match="schedule 'orphan' carries no"):
        await tools.backend_list_schedules()


@pytest.mark.parametrize(
    ("new_schedule", "kind_meta"),
    [(300, {"interval": 300}), ("0 9 * * 1", {"cron_string": "0 9 * * 1"})],
)
async def test_update_to_a_new_cadence_goes_through_the_one_schedule_writer(monkeypatch, new_schedule, kind_meta):
    """A new cadence's entry is built by ``schedule_entry_for``, carrying the job's custom meta and the
    asked first run, and written by ``write_schedule_entry``, whichever kind the new cadence is."""
    store = {"sched-1": echo_schedule_job(meta={"interval": 60.0, "keep": 1, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    zset = bind_stored_schedules(monkeypatch, store)
    built: list[tuple[dict, ScheduleEntry]] = []
    written: list[ScheduleEntry] = []
    build, write = schedule_store.schedule_entry_for, schedule_store.write_schedule_entry

    def _build_spy(cadence, **kwargs):
        entry = build(cadence, **kwargs)
        built.append((kwargs, entry))
        return entry

    async def _write_spy(connection, entry, *args):
        written.append(entry)
        await write(connection, entry, *args)

    monkeypatch.setattr(schedule_store, "schedule_entry_for", _build_spy)
    monkeypatch.setattr(schedule_store, "write_schedule_entry", _write_spy)

    at = datetime(2031, 5, 1, tzinfo=UTC)
    result = await tools.backend_update_schedule("sched-1", new_schedule=new_schedule, next_run_at_ts=at.timestamp())
    assert result["status"] == "updated"
    # The write door's cadence check builds an entry first, then the update builds the one it writes.
    (check_kwargs, _), (kwargs, entry) = built
    assert check_kwargs == {}
    assert kwargs == {"extra_meta": {"keep": 1, "ownership": SCHEDULE_OWNERSHIP_JSON}, "first_run_at": at}
    assert written == [entry]
    assert store["sched-1"].meta == {"keep": 1, "ownership": SCHEDULE_OWNERSHIP_JSON, **kind_meta}
    assert zset["sched-1"] == at.timestamp()


async def test_update_schedule_new_interval_with_explicit_next_run(monkeypatch):
    store = {"sched-1": echo_schedule_job(meta={"interval": 60.0, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    zset = bind_stored_schedules(monkeypatch, store)

    at_ts = datetime(2031, 5, 1, tzinfo=UTC).timestamp()
    result = await tools.backend_update_schedule("sched-1", new_schedule=300, next_run_at_ts=at_ts)
    assert result["status"] == "updated"
    # The re-created interval schedule starts at the requested time.
    assert zset["sched-1"] == at_ts
    assert result["next_run_at_ts"] == at_ts


async def test_update_schedule_new_crontab_with_explicit_next_run(monkeypatch):
    """A new crontab is re-created with the requested run as its first."""
    store = {"sched-1": echo_schedule_job(meta={"interval": 60.0, "ownership": SCHEDULE_OWNERSHIP_JSON})}
    zset = bind_stored_schedules(monkeypatch, store)

    at_ts = datetime(2031, 5, 1, tzinfo=UTC).timestamp()
    result = await tools.backend_update_schedule("sched-1", new_schedule="0 9 * * 1", next_run_at_ts=at_ts)
    assert result["status"] == "updated"
    assert store["sched-1"].meta == {"cron_string": "0 9 * * 1", "ownership": SCHEDULE_OWNERSHIP_JSON}
    assert zset["sched-1"] == at_ts
    assert result["next_run_at_ts"] == at_ts
