"""When a stored schedule runs: the store's writes read by the beat's own scheduler, over one Redis.

The scheduler ticks on a clock the test moves, and each case asserts what is sent and when.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from typing import Any

import pytest
from tai42_contract.backend import CrontabCadence, IntervalCadence, OwnedSchedule, ScheduleRowError
from tai42_kit.settings import reset_all_settings
from tai42_kit.utils.schedule_subject import SCHEDULE_RUNS_AS_ARG

from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.tasks import tool_execution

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


class _SentTask:
    """A sent task's result object, noting the thread it is made on and the one it is freed on."""

    id = "task-1"

    def __init__(self, made_on: list[int], freed_on: list[int]) -> None:
        self._freed_on = freed_on
        made_on.append(threading.get_ident())

    def __del__(self) -> None:
        self._freed_on.append(threading.get_ident())


@pytest.mark.usefixtures("beat")
async def test_run_now_frees_the_sent_task_s_result_object_on_the_thread_that_made_it(
    store: CeleryScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    made_on: list[int] = []
    freed_on: list[int] = []
    monkeypatch.setattr(tool_execution, "apply_async", lambda **_: _SentTask(made_on, freed_on))
    await store.write(record("job", HOURLY))

    assert await store.run_now("job") is True
    # The future that carried the thread's answer is freed at the loop's next turn.
    await asyncio.sleep(0)

    assert freed_on == made_on
    assert made_on != [threading.get_ident()]


async def test_run_now_of_a_name_not_stored_sends_nothing(stub_app: Any, beat: Beat) -> None:
    out = await stub_app.tools.registered["backend_run_schedule_now"]("ghost")
    assert out == {"status": "not_found", "name": "ghost"}
    beat.run_until(5)
    assert beat.sent == []


# --- what a sent job shows of its arguments ------------------------------------


async def test_a_schedule_s_jobs_carry_its_secret_argument_and_show_the_placeholder_for_it(
    store: CeleryScheduleStore, beat: Beat, secret_tool: str
) -> None:
    schedule = record("job", HOURLY)
    await store.write(
        schedule.model_copy(update={"target_name": secret_tool, "kwargs": {"n": "job", "value": "s3cr3t"}})
    )
    beat.run_until(HOUR)
    assert await store.run_now("job") is True
    keyed = OwnedSchedule(owner="deployment", runs_as="key-1", runs_as_fingerprint="fp-1")
    assert await store.set_ownership("job", keyed) is True
    beat.run_until(2 * HOUR)

    assert [kwargs["value"] for _, kwargs in beat.jobs] == ["s3cr3t"] * 3
    assert beat.shown == [str({**kwargs, "value": "[secret]"}) for _, kwargs in beat.jobs]
    assert [kwargs.get(SCHEDULE_RUNS_AS_ARG) for _, kwargs in beat.jobs] == [None, None, "key-1"]


async def test_a_schedule_written_before_its_tool_is_held_fires_with_its_arguments_and_shows_none(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat, secret_tool: str
) -> None:
    held = stub_app.tools.held.pop(secret_tool)
    schedule = record("job", HOURLY)
    await store.write(
        schedule.model_copy(update={"target_name": secret_tool, "kwargs": {"n": "job", "value": "s3cr3t"}})
    )
    stub_app.tools.held[secret_tool] = held
    beat.run_until(HOUR)

    [(_, kwargs)] = beat.jobs
    assert (kwargs["n"], kwargs["value"]) == ("job", "s3cr3t")
    assert beat.shown == [str({**kwargs, "n": "[secret]", "value": "[secret]"})]


async def test_a_schedule_whose_ownership_is_set_while_its_tool_is_gone_shows_no_argument(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat, secret_tool: str
) -> None:
    schedule = record("job", HOURLY)
    await store.write(
        schedule.model_copy(update={"target_name": secret_tool, "kwargs": {"n": "job", "value": "s3cr3t"}})
    )
    held = stub_app.tools.held.pop(secret_tool)
    shared = OwnedSchedule(owner="deployment", visibility="shared", shared_with=["bob"])
    assert await store.set_ownership("job", shared) is True
    stub_app.tools.held[secret_tool] = held
    beat.run_until(HOUR)

    [(_, kwargs)] = beat.jobs
    assert (kwargs["n"], kwargs["value"]) == ("job", "s3cr3t")
    assert beat.shown == [str({**kwargs, "n": "[secret]", "value": "[secret]"})]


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


async def test_a_fire_goes_to_the_queue_the_settings_name_when_it_is_sent(
    store: CeleryScheduleStore, beat: Beat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.write(record("job", IntervalCadence(every=30)))
    try:
        for name, until in (("before", 31), ("after", 61)):
            monkeypatch.setenv("CELERY_QUEUE_NAME", name)
            reset_all_settings()
            beat.run_until(until)
    finally:
        monkeypatch.undo()
        reset_all_settings()

    assert beat.queues == ["before", "after"]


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


# --- a send that fails -------------------------------------------------------


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, beat: Beat) -> dict[str, Any]:
    """The broker the beat sends to: while ``down`` every send raises; ``at_send`` lands an act during a send."""
    state: dict[str, Any] = {"down": True, "attempts": 0}
    send = tool_execution.apply_async

    def apply_async(*args: Any, **kwargs: Any) -> Any:
        state["attempts"] += 1
        if state["down"]:
            if "at_send" in state:
                state.pop("at_send")()
            raise ConnectionError("the broker is away")
        return send(*args, **kwargs)

    monkeypatch.setattr(tool_execution, "apply_async", apply_async)
    return state


@pytest.mark.parametrize("next_run_set", [False, True], ids=["on-the-cadence", "next-run-set"])
@pytest.mark.parametrize(
    ("cadence", "due", "after"),
    [(HOURLY, HOUR, None), (ON_THE_HOUR, TO_THE_HOUR, TO_THE_HOUR + HOUR)],
    ids=["interval", "crontab"],
)
async def test_a_run_whose_send_fails_stays_due_and_is_sent_once_when_the_broker_is_back(
    store: CeleryScheduleStore,
    beat: Beat,
    broker: dict[str, Any],
    cadence: IntervalCadence | CrontabCadence,
    due: float,
    after: float | None,
    next_run_set: bool,
) -> None:
    await store.write(record("job", cadence))
    if next_run_set:
        due = 100.0
        await store.update("job", cadence=None, next_run_at_ts=beat.at(due))

    beat.run_until(due + 150)

    row = await store.read("job")
    assert row is not None
    assert beat.sent == []
    assert broker["attempts"] > 1
    assert row.error is not None
    assert "the broker is away" in row.error.message
    assert row.error.at_iso is not None
    assert await next_run(store, beat, "job") == due

    broker["down"] = False
    back = beat.elapsed
    beat.run_until(back + 61)

    row = await store.read("job")
    assert row is not None
    assert len(beat.sent) == 1
    assert back <= beat.sent[0][1] <= back + 60
    assert row.error is None
    if after is not None:
        expected = TO_THE_HOUR if next_run_set else after
        assert await next_run(store, beat, "job") == expected


async def test_a_failed_send_counts_no_run(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat, broker: dict[str, Any]
) -> None:
    await store.write(record("job", HOURLY))
    beat.sleep_until(HOUR)
    stored = await stub_app.clients.client.hget("redbeat:job", "meta")

    beat.tick()

    assert json.loads(await stub_app.clients.client.hget("redbeat:job", "meta")) == json.loads(stored)


async def test_an_act_that_lands_during_a_failing_send_wins(
    store: CeleryScheduleStore, beat: Beat, broker: dict[str, Any]
) -> None:
    await store.write(record("moved", HOURLY))
    beat.place_at_send("moved", lambda: store.update("moved", cadence=None, next_run_at_ts=beat.at(HOUR + 100)))
    broker["at_send"] = lambda: beat.record([1], {"n": "moved"})

    await beat.run(HOUR)

    # The stand-in's own record of the failed send, through which the act landed.
    beat.sent.clear()
    row = await store.read("moved")
    assert row is not None
    assert row.error is None
    assert await next_run(store, beat, "moved") == HOUR + 100
    broker["down"] = False
    await beat.run(HOUR + 101)
    assert beat.sent == [("moved", HOUR + 100)]


async def test_a_schedule_deleted_during_a_failing_send_stays_deleted(
    stub_app: Any, store: CeleryScheduleStore, beat: Beat, broker: dict[str, Any]
) -> None:
    await store.write(record("job", HOURLY))
    beat.place_at_send("job", lambda: store.delete("job"))
    broker["at_send"] = lambda: beat.record([1], {"n": "job"})

    await beat.run(HOUR)

    assert await stub_app.clients.client.keys("*") == []


async def test_a_send_that_succeeds_keeps_an_error_its_own_run_has_written_meanwhile(
    store: CeleryScheduleStore, beat: Beat, broker: dict[str, Any]
) -> None:
    await store.write(record("job", HOURLY))
    beat.sleep_until(HOUR)
    beat.tick()
    broker["down"] = False
    refusal = ScheduleRowError(message="refused", at_iso="2031-05-01T13:21:00+00:00")
    beat.place_at_send("job", lambda: store.set_fire_error("job", refusal))

    await beat.run(HOUR + 60)

    row = await store.read("job")
    assert row is not None
    assert len(beat.sent) == 1
    assert row.error == refusal
