"""The arq schedule store: a record written as a Redis hash plus the pending job that fires it."""

from __future__ import annotations

from typing import Any

import orjson
import pytest
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord, ScheduleRowError
from tai42_kit.utils.schedule_subject import SCHEDULE_DOOR_ARG

from tai42_backend_arq import scheduler
from tai42_backend_arq.records import ScheduleStoreFormatError
from tai42_backend_arq.schedule_store import ArqScheduleStore

from .conftest import SCHEDULE_OWNERSHIP, handle_of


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


async def test_write_stores_an_interval_schedule_naming_the_tool(redis: Any) -> None:
    await ArqScheduleStore().write(_record(IntervalCadence(every=60)))

    stored = redis._store["arq:schedule:every-min"]
    assert stored[b"target"] == b"tool_execution"
    assert stored[b"cron_or_interval"] == b"60"
    assert stored[b"paused"] == b"false"
    assert orjson.loads(stored[b"schedule"]) == {"kind": "interval", "every": 60.0, "relative": False}
    assert orjson.loads(stored[b"args"]) == []
    assert orjson.loads(stored[b"kwargs"]) == {
        "text": "hi",
        SCHEDULE_DOOR_ARG: "every-min",
        "backend_schedule_target_kind": "tool",
        "backend_tool_name": "sample_tool",
    }


async def test_write_stores_a_crontab_schedule(redis: Any) -> None:
    await ArqScheduleStore().write(_record(CrontabCadence(minute="0", hour="9", day_of_week="1")))

    stored = redis._store["arq:schedule:every-min"]
    assert stored[b"cron_or_interval"] == b"0 9 * * 1"
    assert orjson.loads(stored[b"schedule"])["kind"] == "crontab"


async def test_write_stores_a_paused_record_as_paused(redis: Any) -> None:
    await ArqScheduleStore().write(_record(IntervalCadence(every=60), paused=True))

    assert redis._store["arq:schedule:every-min"][b"paused"] == b"true"


async def test_write_keeps_the_stamped_keys_in_the_fired_kwargs(redis: Any) -> None:
    from tai42_kit.utils.schedule_subject import SCHEDULE_CONTRACT_ARG, SCHEDULE_RUNS_AS_ARG

    contract = {"resume_expr": {"content": "."}}
    await ArqScheduleStore().write(
        _record(IntervalCadence(every=60), **{SCHEDULE_RUNS_AS_ARG: "svc-key", SCHEDULE_CONTRACT_ARG: contract})
    )

    stored = orjson.loads(redis._store["arq:schedule:every-min"][b"kwargs"])
    assert stored[SCHEDULE_RUNS_AS_ARG] == "svc-key"
    assert stored[SCHEDULE_CONTRACT_ARG] == contract


async def test_read_all_keeps_a_name_holding_a_colon_whole(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)).model_copy(update={"name": "team:nightly"}))

    (stored,) = await store.read_all()
    assert stored.name == "team:nightly"
    assert await store.read("team:nightly") == stored


async def test_read_all_is_ordered_by_name_whatever_the_scan_order(redis: Any) -> None:
    store = ArqScheduleStore()
    for name in ("b", "c", "a"):
        await store.write(_record(IntervalCadence(every=60)).model_copy(update={"name": name}))
    assert [stored.name for stored in await store.read_all()] == ["a", "b", "c"]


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
    key = "arq:schedule:every-min"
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


@pytest.mark.parametrize("paused", [None, b"yes"], ids=["missing", "unknown"])
async def test_a_stored_schedule_without_a_readable_paused_flag_raises_naming_it(
    redis: Any, paused: bytes | None
) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    key = "arq:schedule:every-min"
    if paused is None:
        await redis.hdel(key, "paused")
    else:
        await redis.hset(key, "paused", paused)

    with pytest.raises(ScheduleStoreFormatError, match="arq schedule 'every-min' is stored in a format"):
        await store.read("every-min")


async def test_the_ownership_is_stored_beside_the_definition_and_rewritten_alone(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    stored = await store.read("every-min")
    assert stored is not None
    assert stored.ownership == SCHEDULE_OWNERSHIP
    shared = SCHEDULE_OWNERSHIP.model_copy(update={"visibility": "shared", "shared_with": "*"})
    before = dict(redis._store["arq:schedule:every-min"])
    assert await store.set_ownership("every-min", shared) is True
    after = redis._store["arq:schedule:every-min"]
    assert {key: value for key, value in after.items() if key != b"ownership"} == {
        key: value for key, value in before.items() if key != b"ownership"
    }
    reread = await store.read("every-min")
    assert reread is not None
    assert reread.ownership == shared
    assert await store.set_ownership("gone", shared) is False
    assert "arq:schedule:gone" not in redis._store


async def test_a_stored_schedule_without_its_ownership_raises_naming_it(redis: Any) -> None:
    store = ArqScheduleStore()
    await store.write(_record(IntervalCadence(every=60)))
    del redis._store["arq:schedule:every-min"][b"ownership"]
    with pytest.raises(ValueError, match=r"^schedule 'every-min' at arq:schedule:\* holds no ownership fields$"):
        await store.read("every-min")
