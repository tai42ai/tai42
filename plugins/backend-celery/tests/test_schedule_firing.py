"""When a stored schedule runs: the store's writes read by the beat's own scheduler, over one Redis.

The scheduler ticks on a clock the test moves, and each case asserts what is sent and when.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from tai42_contract.backend import CrontabCadence, IntervalCadence

from tai42_backend_celery.core.schedule_store import CeleryScheduleStore

from ._beat_clock import HOUR, HOURLY, ON_THE_HOUR, TO_THE_HOUR, Beat, next_run, record

# --- run now -----------------------------------------------------------------


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
@pytest.mark.parametrize(
    ("cadence", "cadence_run"), [(HOURLY, HOUR), (ON_THE_HOUR, TO_THE_HOUR)], ids=["interval", "crontab"]
)
async def test_run_now_sends_the_stored_job_once_and_leaves_the_schedule_as_it_is(
    stub_app: Any,
    store: CeleryScheduleStore,
    beat: Beat,
    cadence: IntervalCadence | CrontabCadence,
    cadence_run: float,
    paused: bool,
) -> None:
    await store.write(record("job", cadence, paused=paused))
    before = await store.read("job")
    beat.run_until(5)

    assert await stub_app.tools.registered["backend_run_schedule_now"]("job") == {"status": "queued", "name": "job"}

    assert before is not None
    assert beat.jobs == [(before.args, before.kwargs)]
    assert await store.read("job") == before
    beat.run_until(cadence_run + 5)
    assert beat.sent == [("job", 5.0)] + ([] if paused else [("job", cadence_run)])


async def test_run_now_sends_a_schedule_that_has_just_run(store: CeleryScheduleStore, beat: Beat) -> None:
    await store.write(record("job", IntervalCadence(every=30)))
    beat.run_until(31)
    assert await store.run_now("job") is True
    beat.run_until(65)
    assert beat.sent == [("job", 30.0), ("job", 31.0), ("job", 60.0)]


async def test_run_now_of_a_name_not_stored_sends_nothing(stub_app: Any, beat: Beat) -> None:
    out = await stub_app.tools.registered["backend_run_schedule_now"]("ghost")
    assert out == {"status": "not_found", "name": "ghost"}
    beat.run_until(5)
    assert beat.sent == []


# --- a set next run ----------------------------------------------------------


async def test_a_set_next_run_is_sent_once_at_its_time_then_on_the_cadence(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    for name, cadence in (("every", HOURLY), ("cron", ON_THE_HOUR), ("same-second", HOURLY)):
        await store.write(record(name, cadence))
    for name, seconds in (("every", 10.25), ("cron", 20.5), ("same-second", 10.75)):
        assert await store.update(name, cadence=None, next_run_at_ts=beat.at(seconds)) is True
    beat.run_until(10.2)
    assert beat.sent == []

    beat.run_until(HOUR + 60)

    assert beat.sent == [
        ("every", 10.25),
        ("same-second", 10.75),
        ("cron", 20.5),
        ("cron", TO_THE_HOUR),
        ("every", HOUR + 10.25),
        ("same-second", HOUR + 10.75),
    ]


async def test_a_next_run_the_beat_was_down_for_is_sent_once_when_it_is_back(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    await store.write(record("job", HOURLY))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(10))
    beat.sleep_until(100)
    beat.run_until(200)
    assert beat.sent == [("job", 100.0)]
    assert await next_run(store, beat, "job") == HOUR + 100


@pytest.mark.parametrize(
    ("cadence", "runs"),
    [(HOURLY, [HOUR + 20, 2 * HOUR + 20]), (ON_THE_HOUR, [TO_THE_HOUR, TO_THE_HOUR + HOUR])],
    ids=["interval", "crontab"],
)
@pytest.mark.parametrize("next_run_set", [False, True], ids=["on-the-cadence", "next-run-set"])
async def test_a_new_cadence_alone_first_runs_at_its_own_next_time(
    store: CeleryScheduleStore,
    beat: Beat,
    cadence: IntervalCadence | CrontabCadence,
    runs: list[float],
    next_run_set: bool,
) -> None:
    await store.write(record("job", IntervalCadence(every=60)))
    if next_run_set:
        await store.update("job", cadence=None, next_run_at_ts=beat.at(30))
    beat.run_until(20)

    assert await store.update("job", cadence=cadence, next_run_at_ts=None) is True

    assert await next_run(store, beat, "job") == runs[0]
    beat.run_until(runs[1] + 1)
    assert beat.sent == [("job", run) for run in runs]


async def test_a_new_cadence_with_a_next_run_runs_then_and_after_it_on_the_new_cadence(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    await store.write(record("job", IntervalCadence(every=60)))
    await store.update("job", cadence=HOURLY, next_run_at_ts=beat.at(30.5))
    beat.run_until(HOUR + 60)
    assert beat.sent == [("job", 30.5), ("job", HOUR + 30.5)]


# --- pause and resume --------------------------------------------------------


@pytest.mark.parametrize("imported", [False, True], ids=["paused", "imported-paused"])
async def test_a_paused_schedule_passes_its_runs_over_and_resumes_on_its_cadence(
    store: CeleryScheduleStore, beat: Beat, imported: bool
) -> None:
    await store.write(record("job", HOURLY, paused=imported))
    if not imported:
        assert await store.set_paused("job", True) is True

    beat.run_until(5.5 * HOUR)

    assert beat.sent == []
    assert await next_run(store, beat, "job") == 6 * HOUR
    assert await store.set_paused("job", False) is True
    assert await next_run(store, beat, "job") == 6 * HOUR
    beat.run_until(7.5 * HOUR)
    assert beat.sent == [("job", 6 * HOUR), ("job", 7 * HOUR)]


async def test_a_next_run_set_before_a_pause_is_sent_when_resumed_before_it(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    await store.write(record("job", HOURLY))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(100.5))
    await store.set_paused("job", True)
    beat.run_until(50)
    await store.set_paused("job", False)
    beat.run_until(200)
    assert beat.sent == [("job", 100.5)]


async def test_a_next_run_set_and_passed_while_paused_is_not_sent(store: CeleryScheduleStore, beat: Beat) -> None:
    await store.write(record("job", HOURLY, paused=True))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(100))
    beat.run_until(150)
    await store.set_paused("job", False)
    beat.run_until(HOUR + 150)
    assert beat.sent == [("job", HOUR + 100)]


@pytest.mark.parametrize(
    ("cadence", "next_time"), [(HOURLY, 2.5 * HOUR), (ON_THE_HOUR, TO_THE_HOUR + HOUR)], ids=["interval", "crontab"]
)
@pytest.mark.parametrize("next_run_set", [False, True], ids=["on-the-cadence", "next-run-set"])
async def test_a_run_that_came_while_paused_with_no_beat_running_is_moved_on_by_the_resume(
    store: CeleryScheduleStore,
    beat: Beat,
    cadence: IntervalCadence | CrontabCadence,
    next_time: float,
    next_run_set: bool,
) -> None:
    await store.write(record("job", cadence))
    if next_run_set:
        await store.update("job", cadence=None, next_run_at_ts=beat.at(100.5))
    await store.set_paused("job", True)
    beat.sleep_until(1.5 * HOUR)

    assert await store.set_paused("job", False) is True

    assert await next_run(store, beat, "job") == next_time
    beat.run_until(next_time + HOUR + 1)
    assert beat.sent == [("job", next_time), ("job", next_time + HOUR)]


async def test_a_resume_keeps_a_set_next_run_still_to_come(store: CeleryScheduleStore, beat: Beat) -> None:
    await store.write(record("job", HOURLY, paused=True))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(2 * HOUR + 0.5))
    beat.sleep_until(1.5 * HOUR)
    await store.set_paused("job", False)
    assert await next_run(store, beat, "job") == 2 * HOUR
    beat.run_until(2.5 * HOUR)
    assert beat.sent == [("job", 2 * HOUR + 0.5)]


async def test_a_resume_of_an_overdue_schedule_that_is_not_paused_moves_nothing(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    await store.write(record("job", HOURLY))
    beat.sleep_until(1.5 * HOUR)
    assert await store.set_paused("job", False) is True
    assert await next_run(store, beat, "job") == HOUR
    beat.run_until(1.5 * HOUR + 1)
    assert beat.sent == [("job", 1.5 * HOUR)]


# --- a replaced schedule and the pace ----------------------------------------


async def test_a_replaced_schedule_drops_its_old_last_run_and_its_set_next_run(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    await store.write(record("job", HOURLY))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(1010))
    beat.sleep_until(1000)
    await store.write(record("job", IntervalCadence(every=30)))
    assert await next_run(store, beat, "job") == 1030.0
    beat.run_until(1065)
    assert beat.sent == [("job", 1030.0), ("job", 1060.0)]


async def test_an_interval_under_one_second_keeps_its_pace(store: CeleryScheduleStore, beat: Beat) -> None:
    await store.write(record("job", IntervalCadence(every=0.5)))
    beat.run_until(2.1)
    assert beat.sent == [("job", 0.5), ("job", 1.0), ("job", 1.5), ("job", 2.0)]


async def test_the_list_shows_the_next_run_to_come_after_every_change(store: CeleryScheduleStore, beat: Beat) -> None:
    await store.write(record("job", HOURLY))
    assert await next_run(store, beat, "job") == HOUR
    await store.run_now("job")
    assert await next_run(store, beat, "job") == HOUR
    await store.set_paused("job", True)
    assert await next_run(store, beat, "job") == HOUR
    beat.run_until(HOUR + 10)
    assert await next_run(store, beat, "job") == 2 * HOUR
    await store.set_paused("job", False)
    assert await next_run(store, beat, "job") == 2 * HOUR
    await store.update("job", cadence=None, next_run_at_ts=beat.at(HOUR + 20))
    assert await next_run(store, beat, "job") == HOUR + 20
    beat.run_until(HOUR + 30)
    assert await next_run(store, beat, "job") == 2 * HOUR + 20


async def test_an_update_keeps_the_entry_s_last_run_and_run_count(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat
) -> None:
    await store.write(record("job", IntervalCadence(every=30)))
    beat.run_until(31)
    before = json.loads(await stub_app.clients.client.hget("redbeat:job", "meta"))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(40.5))
    after = json.loads(await stub_app.clients.client.hget("redbeat:job", "meta"))
    assert after == {**before, "next_run_at": beat.at(40.5)}
    await store.update("job", cadence=HOURLY, next_run_at_ts=None)
    renewed = json.loads(await stub_app.clients.client.hget("redbeat:job", "meta"))
    assert set(renewed) == set(before)
    assert renewed["total_run_count"] == before["total_run_count"]


async def test_a_crontab_is_listed_at_its_exact_second_after_a_create_an_update_and_a_fire(
    store: CeleryScheduleStore, beat: Beat
) -> None:
    beat.clock_step = timedelta(microseconds=50)
    await store.write(record("created", ON_THE_HOUR))
    await store.write(record("updated", HOURLY))
    await store.update("updated", cadence=ON_THE_HOUR, next_run_at_ts=None)
    assert [await next_run(store, beat, name) for name in ("created", "updated")] == [TO_THE_HOUR, TO_THE_HOUR]

    beat.run_until(TO_THE_HOUR + 1)

    assert beat.sent == [("created", TO_THE_HOUR), ("updated", TO_THE_HOUR)]
    assert await next_run(store, beat, "created") == TO_THE_HOUR + HOUR
