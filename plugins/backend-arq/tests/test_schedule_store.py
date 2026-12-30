"""The arq schedule store: a record written as a Redis hash plus the pending job that fires it."""

from __future__ import annotations

from typing import Any

import meteorjson
import pytest
from tai42_contract.backend import CrontabCadence, IntervalCadence, OwnedSchedule, ScheduleRecord, ScheduleRowError
from tai42_kit.utils.schedule_subject import (
    SCHEDULE_DOOR_ARG,
    SCHEDULE_RUNS_AS_ARG,
    SCHEDULE_RUNS_AS_FINGERPRINT_ARG,
)

from tai42_backend_arq import scheduler
from tai42_backend_arq.records import ScheduleStoreFormatError
from tai42_backend_arq.schedule_store import ArqScheduleStore
from tai42_backend_arq.settings import arq_settings

from .conftest import SCHEDULE_OWNERSHIP, DeleteOnLockRedis, handle_of, stack_named


class _NoJob:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def abort(self, **kwargs: Any) -> bool:
        return True


@pytest.fixture
def redis(fake_redis: Any, bind_pool: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    bind_pool(fake_redis)
    monkeypatch.setattr(scheduler, "job_handle", handle_of(_NoJob))
    return fake_redis


def _record(cadence: Any, *, paused: bool = False, **kwargs: Any) -> ScheduleRecord:
    return ScheduleRecord(
        name="every-min",
        target_kind="tool",
        target_name="sample_tool",
        args=[],
        kwargs={"text": "hi", **kwargs},
        cadence=cadence,
        paused=paused,
        ownership=SCHEDULE_OWNERSHIP,
    )


@pytest.mark.parametrize(
    ("cadence", "reason"),
    [
        (IntervalCadence(every=60, relative=True), "relative interval schedules"),
        (CrontabCadence.model_validate({"expression": "61 * * * *"}), "out of range"),
        (CrontabCadence.model_validate({"expression": "0 0 31 2 *"}), "failed to find next date"),
    ],
    ids=["relative", "invalid", "matches-no-time"],
)
def test_the_store_refuses_a_cadence_arq_cannot_fire(cadence: IntervalCadence | CrontabCadence, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        ArqScheduleStore().check_cadence(cadence)


@pytest.mark.parametrize(
    "cadence", [IntervalCadence(every=60), CrontabCadence.model_validate({"expression": "0 9 * * 1"})]
)
def test_the_store_takes_a_cadence_arq_fires(cadence: IntervalCadence | CrontabCadence) -> None:
    ArqScheduleStore().check_cadence(cadence)


@pytest.mark.parametrize("name", ["my schedule", "team:nightly", ":lock"])
def test_the_store_takes_every_name(name: str) -> None:
    ArqScheduleStore().check_name(name)


async def test_write_stores_an_interval_schedule_naming_the_tool(redis: Any) -> None:
    await ArqScheduleStore().write(_record(IntervalCadence(every=60)))

    stored = redis._store[arq_settings().arq_schedule_key("every-min")]
    assert stored[b"target"] == b"tool_execution"
    assert stored[b"cron_or_interval"] == b"60"
    assert stored[b"paused"] == b"false"
    assert meteorjson.loads(stored[b"schedule"]) == {"kind": "interval", "every": 60.0, "relative": False}
    assert meteorjson.loads(stored[b"args"]) == []
    assert meteorjson.loads(stored[b"kwargs"]) == {
        "text": "hi",
        SCHEDULE_DOOR_ARG: "every-min",
        "backend_schedule_target_kind": "tool",
        "backend_tool_name": "sample_tool",
    }


async def test_two_stacks_on_one_redis_each_keep_their_own_schedule_of_one_name(arq_redis: Any) -> None:
    store = ArqScheduleStore()
    with stack_named("stack-b"):
        await store.write(_record(IntervalCadence(every=60)))
        their_key = arq_settings().arq_schedule_key("every-min")
    theirs = await arq_redis.hgetall(their_key)

    await store.write(_record(IntervalCadence(every=3600)))

    assert await arq_redis.hgetall(their_key) == theirs
    assert [schedule.cadence for schedule in await store.read_all()] == [IntervalCadence(every=3600)]


async def test_write_stores_a_crontab_schedule(redis: Any) -> None:
    await ArqScheduleStore().write(_record(CrontabCadence(minute="0", hour="9", day_of_week="1")))

    stored = redis._store[arq_settings().arq_schedule_key("every-min")]
    assert stored[b"cron_or_interval"] == b"0 9 * * 1"
    assert meteorjson.loads(stored[b"schedule"])["kind"] == "crontab"


async def test_write_stores_a_paused_record_as_paused(redis: Any) -> None:
    await ArqScheduleStore().write(_record(IntervalCadence(every=60), paused=True))

    assert redis._store[arq_settings().arq_schedule_key("every-min")][b"paused"] == b"true"


async def test_write_keeps_the_stamped_keys_in_the_fired_kwargs(redis: Any) -> None:
    from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG, SCHEDULE_RUNS_AS_ARG

    contract = {"resume_expr": {"content": "."}}
    await ArqScheduleStore().write(
        _record(IntervalCadence(every=60), **{SCHEDULE_RUNS_AS_ARG: "svc-key", SCHEDULE_CONTRACT_ARG: contract})
    )

    stored = meteorjson.loads(redis._store[arq_settings().arq_schedule_key("every-min")][b"kwargs"])
    assert stored[SCHEDULE_RUNS_AS_ARG] == "svc-key"
    assert stored[SCHEDULE_CONTRACT_ARG] == contract


async def test_read_all_keeps_a_name_holding_a_colon_whole(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)).model_copy(update={"name": "team:nightly"}))

    (stored,) = await store.read_all()
    assert stored.name == "team:nightly"
    assert await store.read("team:nightly") == stored


async def test_an_update_of_a_schedule_not_stored_is_false(redis: Any) -> None:
    store = ArqScheduleStore()
    assert await store.update("nope", cadence=IntervalCadence(every=120), next_run_at_ts=None) is False
    assert redis._store == {}


_REFUSAL = ScheduleRowError(
    message="the schedule door's identity cannot be bound: it names no key", at_iso="2026-02-01T00:00:00+00:00"
)


async def test_a_refused_fire_is_the_schedule_s_row_error_until_a_fire_clears_it(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))

    assert await store.set_fire_error("every-min", _REFUSAL) is True
    stored = await store.read("every-min")
    assert stored is not None
    assert stored.error == _REFUSAL

    assert await store.set_fire_error("every-min", None) is True
    cleared = await store.read("every-min")
    assert cleared is not None
    assert cleared.error is None


async def test_the_row_error_is_the_later_of_the_recovery_failure_and_the_fire_refusal(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    key = arq_settings().arq_schedule_key("every-min")
    await redis.hset(key, mapping={"recovery_error": "probe failed", "recovery_failed_at": "2026-01-01T00:00:00+00:00"})
    await store.set_fire_error("every-min", _REFUSAL)
    (stored,) = await store.read_all()
    assert stored.error == _REFUSAL

    await redis.hset(key, mapping={"recovery_failed_at": "2026-03-01T00:00:00+00:00"})
    (stored,) = await store.read_all()
    assert stored.error == ScheduleRowError(message="probe failed", at_iso="2026-03-01T00:00:00+00:00")


async def test_a_fire_error_of_a_schedule_not_stored_writes_nothing(redis: Any) -> None:
    store = ArqScheduleStore()
    assert await store.set_fire_error("gone", _REFUSAL) is False
    assert await store.set_fire_error("gone", None) is False
    assert redis._store == {}


_FAILED = ScheduleRowError(message="the target is down", at_iso="2026-02-03T00:00:00+00:00")
_OLDER = ScheduleRowError(message="older", at_iso="2026-01-01T00:00:00+00:00")
_AT_ONCE = ScheduleRowError(message="written at the read's moment", at_iso=_REFUSAL.at_iso)
_NEWER = ScheduleRowError(message="newer", at_iso="2026-02-02T00:00:00+00:00")


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
@pytest.mark.parametrize("held", [None, _REFUSAL, _OLDER], ids=["cleared", "as-read", "older"])
async def test_a_fire_s_outcome_replaces_an_error_not_written_since_the_fire_s_read(
    redis: Any, held: ScheduleRowError | None, outcome: ScheduleRowError | None
) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    await store.set_fire_error("every-min", held)

    assert await store.set_fire_outcome("every-min", outcome, read=_REFUSAL) is True
    stored = await store.read("every-min")
    assert stored is not None
    assert stored.error == outcome


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
@pytest.mark.parametrize(
    ("held", "read"),
    [(_NEWER, _REFUSAL), (_AT_ONCE, _REFUSAL), (_REFUSAL, None)],
    ids=["newer", "at-once", "none-read"],
)
async def test_an_error_written_since_the_fire_s_read_stands_over_its_outcome(
    redis: Any, held: ScheduleRowError, read: ScheduleRowError | None, outcome: ScheduleRowError | None
) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    await store.set_fire_error("every-min", held)

    assert await store.set_fire_outcome("every-min", outcome, read=read) is True
    stored = await store.read("every-min")
    assert stored is not None
    assert stored.error == held


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
async def test_a_fire_s_outcome_of_a_schedule_not_stored_writes_nothing(
    redis: Any, outcome: ScheduleRowError | None
) -> None:
    assert await ArqScheduleStore().set_fire_outcome("gone", outcome, read=None) is False
    assert redis._store == {}


@pytest.mark.parametrize("outcome", [_FAILED, None], ids=["fails", "works"])
async def test_a_fire_s_outcome_neither_waits_on_the_watchdog_s_later_failure_nor_touches_it(
    redis: Any, outcome: ScheduleRowError | None
) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    await store.set_fire_error("every-min", _OLDER)
    recovery = {"recovery_error": "probe failed", "recovery_failed_at": "2026-03-01T00:00:00+00:00"}
    await redis.hset(arq_settings().arq_schedule_key("every-min"), mapping=recovery)

    assert await store.set_fire_outcome("every-min", outcome, read=_OLDER) is True
    stored = await store.read("every-min")
    assert stored is not None
    assert stored.error == ScheduleRowError(message="probe failed", at_iso="2026-03-01T00:00:00+00:00")

    await redis.hdel(arq_settings().arq_schedule_key("every-min"), *recovery)
    cleared = await store.read("every-min")
    assert cleared is not None
    assert cleared.error == outcome


@pytest.mark.parametrize("paused", [None, b"yes"], ids=["missing", "unknown"])
async def test_a_stored_schedule_without_a_readable_paused_flag_raises_naming_it(
    redis: Any, paused: bytes | None
) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    key = arq_settings().arq_schedule_key("every-min")
    if paused is None:
        await redis.hdel(key, "paused")
    else:
        await redis.hset(key, "paused", paused)

    with pytest.raises(ScheduleStoreFormatError, match="arq schedule 'every-min' is stored in a format"):
        await store.read("every-min")


def _keyed(**fields: Any) -> OwnedSchedule:
    """The stored schedule's ownership with ``fields`` changed, as the one ownership check reads it."""
    return OwnedSchedule.model_validate({**SCHEDULE_OWNERSHIP.model_dump(), **fields})


async def test_set_ownership_writes_the_fields_and_the_key_pair_and_keeps_the_rest(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    before = await store.read("every-min")
    assert before is not None
    assert before.ownership == SCHEDULE_OWNERSHIP
    enqueued = list(redis.enqueued)

    keyed = _keyed(runs_as="key-1", runs_as_fingerprint="fp-1", visibility="shared", shared_with=["bob"])
    assert await store.set_ownership("every-min", keyed) is True
    assert await store.read("every-min") == before.model_copy(
        update={
            "ownership": keyed.stored_ownership(),
            "kwargs": {**before.kwargs, SCHEDULE_RUNS_AS_ARG: "key-1", SCHEDULE_RUNS_AS_FINGERPRINT_ARG: "fp-1"},
        }
    )

    assert await store.set_ownership("every-min", _keyed()) is True
    assert await store.read("every-min") == before
    assert redis.enqueued == enqueued


async def test_an_owner_act_on_a_schedule_deleted_meanwhile_stores_nothing(redis: Any, bind_pool: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    bind_pool(DeleteOnLockRedis(redis, arq_settings().arq_schedule_key("every-min")))
    assert await store.set_ownership("every-min", _keyed(enabled=False)) is False
    assert arq_settings().arq_schedule_key("every-min") not in redis._store


async def test_a_stored_schedule_without_its_ownership_raises_naming_it(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    del redis._store[arq_settings().arq_schedule_key("every-min")][b"ownership"]
    with pytest.raises(ValueError, match=r"^schedule 'every-min' at arq:queue:schedule:\* holds no ownership fields$"):
        await store.read("every-min")
