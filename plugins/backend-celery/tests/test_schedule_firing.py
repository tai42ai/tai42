"""When a stored schedule runs: the store's writes read by the beat's own scheduler, over one Redis.

The scheduler ticks on a clock the test moves, and each case asserts what is sent and when.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis
import pytest
from tai42_contract.backend import CrontabCadence, IntervalCadence, ScheduleRecord

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.beat_scheduler import ProgressReportingScheduler
from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.tasks import tool_execution

from .conftest import SCHEDULE_OWNERSHIP

_START = datetime(2031, 5, 1, 12, 20, 0, tzinfo=UTC)
_HOUR = 3600.0
_HOURLY = IntervalCadence(every=_HOUR)
#: At :00 of every hour, 40 minutes after the start.
_ON_THE_HOUR = CrontabCadence(minute="0")
_TO_THE_HOUR = 2400.0


class _Beat:
    """The beat's scheduler on a clock of its own, and every job sent, by it or by the store.

    ``sent`` holds each job's ``n`` argument and the seconds since the start it was sent at.
    """

    def __init__(self) -> None:
        self.now = _START
        self.sent: list[tuple[str, float]] = []
        self.jobs: list[tuple[list[Any], dict[str, Any]]] = []
        scheduler: Any = ProgressReportingScheduler(celery_app, lazy=True)
        scheduler.lock_key = None
        scheduler.producer = None
        self._scheduler = scheduler

    @property
    def elapsed(self) -> float:
        return (self.now - _START).total_seconds()

    def at(self, seconds: float) -> float:
        """The POSIX timestamp ``seconds`` after the start."""
        return _START.timestamp() + seconds

    def record(self, args: list[Any], kwargs: dict[str, Any], **_: Any) -> None:
        self.jobs.append((list(args), dict(kwargs)))
        self.sent.append((kwargs["n"], round(self.elapsed, 2)))

    def run_until(self, seconds: float) -> None:
        """Tick as the beat service does, sleeping what each tick returns, until ``seconds`` after the start."""
        end = _START + timedelta(seconds=seconds)
        while self.now < end:
            wait = self._scheduler.tick()
            self.now = min(end, self.now + timedelta(seconds=max(wait, 0.001)))
        self._scheduler.tick()

    def sleep_until(self, seconds: float) -> None:
        """Let the time pass with no beat running."""
        self.now = _START + timedelta(seconds=seconds)


@pytest.fixture
def beat(stub_app: Any, monkeypatch: pytest.MonkeyPatch) -> _Beat:
    server = fakeredis.FakeServer()
    stub_app.clients.client = fakeredis.FakeAsyncRedis(server=server)
    monkeypatch.setattr(
        celery_app, "redbeat_redis", fakeredis.FakeRedis(server=server, decode_responses=True), raising=False
    )
    monkeypatch.setattr(celery_app, "beat_reporter", lambda *, next_within: None)
    beat = _Beat()
    monkeypatch.setattr(celery_app, "now", lambda: beat.now)
    monkeypatch.setattr(tool_execution, "apply_async", beat.record)
    return beat


@pytest.fixture
def store() -> CeleryScheduleStore:
    return CeleryScheduleStore()


def _record(name: str, cadence: IntervalCadence | CrontabCadence, *, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name=name,
        target_kind="tool",
        target_name="sample_tool",
        args=[1],
        kwargs={"n": name},
        cadence=cadence,
        paused=paused,
        ownership=SCHEDULE_OWNERSHIP,
    )


async def _next_run(store: CeleryScheduleStore, beat: _Beat, name: str) -> float:
    """The next run the store lists for ``name``, in seconds after the start."""
    (row,) = [row for row in await store.read_all() if row.name == name]
    assert row.next_run_at_ts is not None
    return row.next_run_at_ts - _START.timestamp()


# --- run now -----------------------------------------------------------------


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
@pytest.mark.parametrize(
    ("cadence", "cadence_run"), [(_HOURLY, _HOUR), (_ON_THE_HOUR, _TO_THE_HOUR)], ids=["interval", "crontab"]
)
async def test_run_now_sends_the_stored_job_once_and_leaves_the_schedule_as_it_is(
    stub_app: Any,
    store: CeleryScheduleStore,
    beat: _Beat,
    cadence: IntervalCadence | CrontabCadence,
    cadence_run: float,
    paused: bool,
) -> None:
    await store.write(_record("job", cadence, paused=paused))
    before = await store.read("job")
    beat.run_until(5)

    assert await stub_app.tools.registered["backend_run_schedule_now"]("job") == {"status": "queued", "name": "job"}

    assert before is not None
    assert beat.jobs == [(before.args, before.kwargs)]
    assert await store.read("job") == before
    beat.run_until(cadence_run + 5)
    assert beat.sent == [("job", 5.0)] + ([] if paused else [("job", cadence_run)])


async def test_run_now_sends_a_schedule_that_has_just_run(store: CeleryScheduleStore, beat: _Beat) -> None:
    await store.write(_record("job", IntervalCadence(every=30)))
    beat.run_until(31)
    assert await store.run_now("job") is True
    beat.run_until(65)
    assert beat.sent == [("job", 30.0), ("job", 31.0), ("job", 60.0)]


async def test_run_now_of_a_name_not_stored_sends_nothing(stub_app: Any, beat: _Beat) -> None:
    out = await stub_app.tools.registered["backend_run_schedule_now"]("ghost")
    assert out == {"status": "not_found", "name": "ghost"}
    beat.run_until(5)
    assert beat.sent == []


# --- a set next run ----------------------------------------------------------


async def test_a_set_next_run_is_sent_once_at_its_time_then_on_the_cadence(
    store: CeleryScheduleStore, beat: _Beat
) -> None:
    for name, cadence in (("every", _HOURLY), ("cron", _ON_THE_HOUR), ("same-second", _HOURLY)):
        await store.write(_record(name, cadence))
    for name, seconds in (("every", 10.25), ("cron", 20.5), ("same-second", 10.75)):
        assert await store.update(name, cadence=None, next_run_at_ts=beat.at(seconds)) is True
    beat.run_until(10.2)
    assert beat.sent == []

    beat.run_until(_HOUR + 60)

    assert beat.sent == [
        ("every", 10.25),
        ("same-second", 10.75),
        ("cron", 20.5),
        ("cron", _TO_THE_HOUR),
        ("every", _HOUR + 10.25),
        ("same-second", _HOUR + 10.75),
    ]


async def test_a_next_run_the_beat_was_down_for_is_sent_once_when_it_is_back(
    store: CeleryScheduleStore, beat: _Beat
) -> None:
    await store.write(_record("job", _HOURLY))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(10))
    beat.sleep_until(100)
    beat.run_until(200)
    assert beat.sent == [("job", 100.0)]
    assert await _next_run(store, beat, "job") == _HOUR + 100


@pytest.mark.parametrize(
    ("cadence", "runs"),
    [(_HOURLY, [_HOUR + 20, 2 * _HOUR + 20]), (_ON_THE_HOUR, [_TO_THE_HOUR, _TO_THE_HOUR + _HOUR])],
    ids=["interval", "crontab"],
)
@pytest.mark.parametrize("next_run_set", [False, True], ids=["on-the-cadence", "next-run-set"])
async def test_a_new_cadence_alone_first_runs_at_its_own_next_time(
    store: CeleryScheduleStore,
    beat: _Beat,
    cadence: IntervalCadence | CrontabCadence,
    runs: list[float],
    next_run_set: bool,
) -> None:
    await store.write(_record("job", IntervalCadence(every=60)))
    if next_run_set:
        await store.update("job", cadence=None, next_run_at_ts=beat.at(30))
    beat.run_until(20)

    assert await store.update("job", cadence=cadence, next_run_at_ts=None) is True

    assert await _next_run(store, beat, "job") == runs[0]
    beat.run_until(runs[1] + 1)
    assert beat.sent == [("job", run) for run in runs]


async def test_a_new_cadence_with_a_next_run_runs_then_and_after_it_on_the_new_cadence(
    store: CeleryScheduleStore, beat: _Beat
) -> None:
    await store.write(_record("job", IntervalCadence(every=60)))
    await store.update("job", cadence=_HOURLY, next_run_at_ts=beat.at(30.5))
    beat.run_until(_HOUR + 60)
    assert beat.sent == [("job", 30.5), ("job", _HOUR + 30.5)]


# --- pause and resume --------------------------------------------------------


@pytest.mark.parametrize("imported", [False, True], ids=["paused", "imported-paused"])
async def test_a_paused_schedule_passes_its_runs_over_and_resumes_on_its_cadence(
    store: CeleryScheduleStore, beat: _Beat, imported: bool
) -> None:
    await store.write(_record("job", _HOURLY, paused=imported))
    if not imported:
        assert await store.set_paused("job", True) is True

    beat.run_until(5.5 * _HOUR)

    assert beat.sent == []
    assert await _next_run(store, beat, "job") == 6 * _HOUR
    assert await store.set_paused("job", False) is True
    assert await _next_run(store, beat, "job") == 6 * _HOUR
    beat.run_until(7.5 * _HOUR)
    assert beat.sent == [("job", 6 * _HOUR), ("job", 7 * _HOUR)]


async def test_a_next_run_set_before_a_pause_is_sent_when_resumed_before_it(
    store: CeleryScheduleStore, beat: _Beat
) -> None:
    await store.write(_record("job", _HOURLY))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(100.5))
    await store.set_paused("job", True)
    beat.run_until(50)
    await store.set_paused("job", False)
    beat.run_until(200)
    assert beat.sent == [("job", 100.5)]


async def test_a_next_run_set_and_passed_while_paused_is_not_sent(store: CeleryScheduleStore, beat: _Beat) -> None:
    await store.write(_record("job", _HOURLY, paused=True))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(100))
    beat.run_until(150)
    await store.set_paused("job", False)
    beat.run_until(_HOUR + 150)
    assert beat.sent == [("job", _HOUR + 100)]


# --- a replaced schedule and the pace ----------------------------------------


async def test_a_replaced_schedule_drops_its_old_last_run_and_its_set_next_run(
    store: CeleryScheduleStore, beat: _Beat
) -> None:
    await store.write(_record("job", _HOURLY))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(1010))
    beat.sleep_until(1000)
    await store.write(_record("job", IntervalCadence(every=30)))
    assert await _next_run(store, beat, "job") == 1030.0
    beat.run_until(1065)
    assert beat.sent == [("job", 1030.0), ("job", 1060.0)]


async def test_an_interval_under_one_second_keeps_its_pace(store: CeleryScheduleStore, beat: _Beat) -> None:
    await store.write(_record("job", IntervalCadence(every=0.5)))
    beat.run_until(2.1)
    assert beat.sent == [("job", 0.5), ("job", 1.0), ("job", 1.5), ("job", 2.0)]


async def test_the_list_shows_the_next_run_to_come_after_every_change(store: CeleryScheduleStore, beat: _Beat) -> None:
    await store.write(_record("job", _HOURLY))
    assert await _next_run(store, beat, "job") == _HOUR
    await store.run_now("job")
    assert await _next_run(store, beat, "job") == _HOUR
    await store.set_paused("job", True)
    assert await _next_run(store, beat, "job") == _HOUR
    beat.run_until(_HOUR + 10)
    assert await _next_run(store, beat, "job") == 2 * _HOUR
    await store.set_paused("job", False)
    assert await _next_run(store, beat, "job") == 2 * _HOUR
    await store.update("job", cadence=None, next_run_at_ts=beat.at(_HOUR + 20))
    assert await _next_run(store, beat, "job") == _HOUR + 20
    beat.run_until(_HOUR + 30)
    assert await _next_run(store, beat, "job") == 2 * _HOUR + 20


async def test_an_update_keeps_the_entry_s_last_run_and_run_count(
    stub_app: Any, store: CeleryScheduleStore, beat: _Beat
) -> None:
    await store.write(_record("job", IntervalCadence(every=30)))
    beat.run_until(31)
    before = json.loads(await stub_app.clients.client.hget("redbeat:job", "meta"))
    await store.update("job", cadence=None, next_run_at_ts=beat.at(40.5))
    after = json.loads(await stub_app.clients.client.hget("redbeat:job", "meta"))
    assert after == {**before, "next_run_at": beat.at(40.5)}
    await store.update("job", cadence=_HOURLY, next_run_at_ts=None)
    renewed = json.loads(await stub_app.clients.client.hget("redbeat:job", "meta"))
    assert set(renewed) == set(before)
    assert renewed["total_run_count"] == before["total_run_count"]
