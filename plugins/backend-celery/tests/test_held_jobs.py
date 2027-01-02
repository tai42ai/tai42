"""The jobs held in the schedule store until their time, sent by the beat's own scheduler over one Redis.

The scheduler ticks on a clock the test moves; the broker is a Redis one with a visibility timeout of
:data:`LIMIT` seconds. A task sent at once and one sent by the beat meet the same recorder.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from redbeat.schedulers import get_redis
from tai42_contract.backend import CallbackSchema
from tai42_kit.settings import reset_all_settings

from tai42_backend_celery.core import inspection
from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.beat_scheduler import ProgressReportingScheduler
from tai42_backend_celery.core.inspection import CeleryInspection
from tai42_backend_celery.core.schedule_store import CeleryScheduleStore
from tai42_backend_celery.core.task_door import CeleryTaskDoor
from tai42_backend_celery.core.tasks import CALLBACK_TASK, tool_execution

from ._beat_clock import HOURLY, START, Beat, record
from .conftest import ReleaseRecorder

LIMIT = 100
JOB = {"backend_tool_name": "echo", "n": "job"}
#: What a message shows of :data:`JOB`.
SHOWN = "{'backend_tool_name': 'echo', 'n': 'job'}"


@pytest.fixture(autouse=True)
def _job_tool_held(plain_tool: str) -> None:
    """The app holds the tool :data:`JOB` names."""
    assert plain_tool == JOB["backend_tool_name"]


class _Sends:
    """Every send of ``tool_execution``, with its options and the seconds since the start; ``failures`` raise first."""

    def __init__(self, beat: Beat) -> None:
        self._beat = beat
        self.calls: list[tuple[float, dict[str, Any]]] = []
        self.failures = 0

    def __call__(self, args: Any = None, kwargs: Any = None, producer: Any = None, **options: Any) -> Any:
        if self.failures:
            self.failures -= 1
            raise ConnectionError("no broker")
        self._beat.record(args, kwargs, **options)
        self.calls.append((round(self._beat.elapsed, 2), options))
        return SimpleNamespace(id=options.get("task_id", "sent-at-once"), backend=ReleaseRecorder())


class _Workers:
    """The app's control: no worker answers a revoke, and ``held`` is what a worker answers to hold."""

    def __init__(self) -> None:
        self.held: dict[str, Any] = {}
        self.revoked: list[str] = []

    def revoke(self, task_id: str, **_: Any) -> list[Any]:
        self.revoked.append(task_id)
        return []

    def inspect(self, destination: Any = None, timeout: float | None = None) -> Any:
        return SimpleNamespace(scheduled=lambda: self.held)


@pytest.fixture
def redis_broker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A Redis broker, and a schedule store whose address is given."""
    monkeypatch.setenv("CELERY_BROKER_WRITE_URL", "redis://broker.example:6379/0")
    monkeypatch.setitem(celery_app.conf, "broker_transport_options", {"visibility_timeout": LIMIT})
    monkeypatch.setenv("CELERY_REDBEAT_REDIS_URL", "redis://store.example:6379/0")
    reset_all_settings()
    yield
    monkeypatch.undo()
    reset_all_settings()


@pytest.fixture
def no_store_address(redis_broker: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The schedule store's address is given nowhere, and reading the store fails."""
    for name in ("CELERY_REDBEAT_REDIS_URL", "TAI_DEFAULT_REDIS_URL"):
        monkeypatch.delenv(name, raising=False)
    reset_all_settings()
    monkeypatch.setattr(celery_app, "redbeat_redis", object(), raising=False)


@pytest.fixture
def sends(beat: Beat, redis_broker: None, monkeypatch: pytest.MonkeyPatch) -> _Sends:
    sends = _Sends(beat)
    monkeypatch.setattr(tool_execution, "apply_async", sends)
    return sends


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch) -> _Workers:
    workers = _Workers()
    monkeypatch.setattr(inspection, "celery_app", SimpleNamespace(control=workers))
    monkeypatch.setattr(
        inspection,
        "AsyncResult",
        lambda task_id, app=None: SimpleNamespace(id=task_id, state="PENDING", backend=ReleaseRecorder()),
    )
    return workers


def _in(seconds: float) -> datetime:
    return START + timedelta(seconds=seconds)


async def _submit(callback: CallbackSchema | None = None, **options: Any) -> str:
    return await CeleryTaskDoor().submit((1,), JOB, options, callback)


async def _scheduled() -> dict[str, float]:
    return await CeleryInspection("celery").scheduled_tasks()


async def _cancel(task_id: str, terminate: bool = False) -> str:
    return await CeleryInspection("celery").cancel(task_id, terminate)


def _stored_keys() -> list[str]:
    client: Any = get_redis(celery_app)
    return client.keys("*")


@pytest.mark.parametrize("due", [{"eta": _in(LIMIT)}, {"countdown": float(LIMIT)}], ids=["eta", "countdown"])
async def test_a_job_held_for_the_brokers_limit_is_sent_once_by_the_beat_at_its_time(
    beat: Beat, sends: _Sends, workers: _Workers, due: dict[str, Any]
) -> None:
    task_id = await _submit(**due)
    assert sends.calls == []
    assert await _scheduled() == {task_id: beat.at(LIMIT)}

    beat.run_until(3 * LIMIT)

    assert sends.calls == [(LIMIT, {"task_id": task_id, "queue": "celery", "kwargsrepr": SHOWN})]
    assert beat.jobs == [([1], JOB)]
    assert await _scheduled() == {}
    assert _stored_keys() == []


async def test_a_held_job_is_sent_with_its_secret_argument_and_the_text_that_shows_the_placeholder_for_it(
    beat: Beat, sends: _Sends, secret_tool: str
) -> None:
    kwargs = {"backend_tool_name": secret_tool, "n": "job", "value": "s3cr3t"}
    await CeleryTaskDoor().submit((), kwargs, {"countdown": float(LIMIT)}, None)

    beat.run_until(2 * LIMIT)

    assert beat.jobs == [([], kwargs)]
    assert beat.shown == ["{'backend_tool_name': 'keep_secret', 'n': 'job', 'value': '[secret]'}"]


@pytest.mark.parametrize("due", [{"eta": _in(LIMIT - 1)}, {"countdown": LIMIT - 1.0}], ids=["eta", "countdown"])
async def test_a_job_held_for_less_is_sent_at_once_with_its_time(sends: _Sends, due: dict[str, Any]) -> None:
    assert await _submit(**due) == "sent-at-once"

    assert sends.calls == [(0, {**due, "queue": "celery", "kwargsrepr": SHOWN})]
    assert _stored_keys() == []


async def test_a_job_on_another_broker_is_sent_at_once_however_long_its_hold(
    sends: _Sends, workers: _Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CELERY_BROKER_WRITE_URL", "amqp://broker.example//")
    monkeypatch.setitem(celery_app.conf, "broker_transport_options", {})

    await _submit(eta=_in(2 * 86400))

    assert sends.calls == [(0, {"eta": _in(2 * 86400), "queue": "celery", "kwargsrepr": SHOWN})]
    assert _stored_keys() == []


async def test_another_brokers_list_does_not_need_the_schedule_store(
    workers: _Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CELERY_BROKER_WRITE_URL", "amqp://broker.example//")
    monkeypatch.setattr(celery_app, "redbeat_redis", object(), raising=False)

    assert await _scheduled() == {}


@pytest.mark.usefixtures("redis_broker")
async def test_the_cancel_of_a_task_sent_at_once_does_not_need_the_schedule_store(
    workers: _Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(celery_app, "redbeat_redis", object(), raising=False)

    assert await _cancel("t1") == "Task t1 revoke requested but not confirmed (status: PENDING)"


@pytest.mark.parametrize(("hold", "at_once"), [(3599.0, True), (3600.0, False)])
async def test_the_limit_is_the_brokers_own_where_none_is_set(
    sends: _Sends, monkeypatch: pytest.MonkeyPatch, hold: float, at_once: bool
) -> None:
    monkeypatch.setitem(celery_app.conf, "broker_transport_options", {})

    await _submit(countdown=hold)

    assert bool(sends.calls) is at_once


async def test_a_job_whose_time_comes_with_no_beat_waits_and_runs_once_when_one_starts(
    beat: Beat, sends: _Sends, workers: _Workers
) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    beat.sleep_until(10 * LIMIT)
    assert await _scheduled() == {task_id: beat.at(LIMIT)}
    assert sends.calls == []

    beat.run_until(12 * LIMIT)

    assert [(at, options["task_id"]) for at, options in sends.calls] == [(10 * LIMIT, task_id)]


@pytest.mark.parametrize("terminate", [False, True])
@pytest.mark.parametrize("time_has_come", [False, True])
async def test_a_cancelled_job_is_never_sent(
    beat: Beat, sends: _Sends, workers: _Workers, terminate: bool, time_has_come: bool
) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    if time_has_come:
        beat.sleep_until(2 * LIMIT)

    assert await _cancel(task_id, terminate) == f"Task {task_id} revoked"

    assert workers.revoked == [task_id]
    assert await _scheduled() == {}
    assert _stored_keys() == []
    beat.run_until(5 * LIMIT)
    assert sends.calls == []


async def test_a_cancel_while_the_beat_claims_the_job_wins(beat: Beat, sends: _Sends, workers: _Workers) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    beat.sleep_until(LIMIT)
    replies: list[str] = []

    async def cancel() -> None:
        replies.append(await _cancel(task_id))

    # The beat's second load of the entry is the claim's own.
    beat.place_after_load(f":{task_id}", 2, cancel)
    await beat.run(3 * LIMIT)

    assert replies == [f"Task {task_id} revoked"]
    assert sends.calls == []
    assert _stored_keys() == []


async def test_a_cancel_while_the_beat_sends_the_job_reads_as_the_workers_answer(
    beat: Beat, sends: _Sends, workers: _Workers
) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    replies: list[str] = []

    async def cancel() -> None:
        replies.append(await _cancel(task_id))

    beat.place_at_send("job", cancel)
    await beat.run(3 * LIMIT)

    assert replies == [f"Task {task_id} revoke requested but not confirmed (status: PENDING)"]
    assert workers.revoked == [task_id]
    assert len(sends.calls) == 1
    assert _stored_keys() == []


async def test_two_beats_send_the_job_once(beat: Beat, sends: _Sends, workers: _Workers) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    beat.sleep_until(LIMIT)
    other: Any = ProgressReportingScheduler(celery_app, lazy=True)
    other.lock_key = None
    other.producer = None

    async def other_beat_ticks() -> None:
        beat.now += timedelta(milliseconds=1)
        other.tick()

    # The other beat fires the job between this beat's read of it and its claim.
    beat.place_after_load(f":{task_id}", 2, other_beat_ticks)
    await beat.run(3 * LIMIT)

    assert [options["task_id"] for _, options in sends.calls] == [task_id]


async def test_a_failed_send_leaves_the_job_due_and_the_next_tick_sends_it_once(
    beat: Beat, sends: _Sends, workers: _Workers
) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    sends.failures = 1
    beat.run_until(LIMIT)
    assert sends.calls == []
    assert await _scheduled() == {task_id: beat.at(LIMIT)}

    beat.run_until(5 * LIMIT)

    assert [(options["task_id"], options["kwargsrepr"]) for _, options in sends.calls] == [(task_id, SHOWN)]
    assert _stored_keys() == []


async def test_a_held_job_keeps_its_options_its_callback_and_its_expiry(beat: Beat, sends: _Sends) -> None:
    callback = CallbackSchema(tool="follow_up")
    task_id = await _submit(callback, eta=_in(LIMIT), expires=600.0, priority=3, queue="gpu")

    beat.run_until(2 * LIMIT)

    [(_, options)] = sends.calls
    link = options.pop("link")
    assert options == {
        "task_id": task_id,
        "queue": "celery.gpu",
        "priority": 3,
        "expires": _in(600).isoformat(),
        "kwargsrepr": SHOWN,
    }
    assert (link["task"], link["args"], link["options"]["queue"]) == (
        CALLBACK_TASK,
        [callback.model_dump(mode="json")],
        "celery.gpu",
    )


async def test_an_argument_with_a_type_key_reaches_the_job_as_it_was_given(beat: Beat, sends: _Sends) -> None:
    kwargs = {"n": "job", "document": {"__type__": "crontab", "text": "é"}}
    await CeleryTaskDoor().submit((), kwargs, {"countdown": float(LIMIT)}, None)

    beat.run_until(2 * LIMIT)

    assert beat.jobs == [([], kwargs)]


async def test_a_held_job_is_no_schedule(
    beat: Beat, sends: _Sends, workers: _Workers, store: CeleryScheduleStore
) -> None:
    await store.write(record("hourly", HOURLY))
    task_id = await _submit(countdown=float(LIMIT))

    assert [stored.name for stored in await store.read_all()] == ["hourly"]
    assert await store.read(f":{task_id}") is None
    assert await _scheduled() == {task_id: beat.at(LIMIT)}


async def test_the_jobs_the_workers_hold_and_those_the_store_holds_are_listed_together(
    beat: Beat, sends: _Sends, workers: _Workers
) -> None:
    task_id = await _submit(countdown=float(LIMIT))
    workers.held = {"celery@a": [{"eta": _in(5).isoformat(), "request": {"id": "t1"}}]}

    assert await _scheduled() == {"t1": beat.at(5), task_id: beat.at(LIMIT)}


@pytest.mark.usefixtures("no_store_address")
async def test_with_no_store_address_given_the_list_is_the_workers_own(
    beat: Beat, sends: _Sends, workers: _Workers
) -> None:
    workers.held = {"celery@a": [{"eta": _in(5).isoformat(), "request": {"id": "t1"}}]}

    assert await _scheduled() == {"t1": beat.at(5)}


@pytest.mark.usefixtures("no_store_address")
async def test_with_no_store_address_given_a_job_to_hold_is_refused_naming_the_setting(sends: _Sends) -> None:
    with pytest.raises(ValueError, match="CELERY_REDBEAT_REDIS_URL"):
        await _submit(countdown=float(LIMIT))

    assert sends.calls == []
    assert await _submit(countdown=LIMIT - 1.0) == "sent-at-once"


@pytest.mark.usefixtures("no_store_address")
async def test_with_no_store_address_given_a_cancel_asks_the_workers(workers: _Workers) -> None:
    assert await _cancel("held-1") == "Task held-1 revoke requested but not confirmed (status: PENDING)"


async def test_the_shared_default_address_gives_the_store_s(
    beat: Beat, sends: _Sends, workers: _Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CELERY_REDBEAT_REDIS_URL")
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://shared.example:6379/0")
    reset_all_settings()

    task_id = await _submit(countdown=float(LIMIT))

    assert await _scheduled() == {task_id: beat.at(LIMIT)}


async def test_a_held_call_the_beat_cannot_read_stops_no_other_run(
    beat: Beat, sends: _Sends, workers: _Workers, store: CeleryScheduleStore
) -> None:
    await store.write(record("hourly", HOURLY))
    client: Any = get_redis(celery_app)
    bad = await _submit(countdown=float(LIMIT))
    definition = json.loads(client.hget(f"redbeat::{bad}", "definition"))
    definition["held_call"][2] = "cut short"
    client.hset(f"redbeat::{bad}", "definition", json.dumps(definition))
    good = await _submit(countdown=LIMIT + 5.0)

    beat.run_until(3700)

    assert [(n, at) for n, at in beat.sent if n == "job"] == [("job", LIMIT + 5)]
    assert [n for n, _ in beat.sent] == ["job", "hourly"]
    assert sends.calls[0][1]["task_id"] == good
    assert await _scheduled() == {bad: beat.at(LIMIT)}
    assert "Couldn't read the call of the held job" in client.hget(f"redbeat::{bad}", "fire_error")
    assert (await store.read_all())[0].error is None

    assert await _cancel(bad) == f"Task {bad} revoked"
    assert await _scheduled() == {}
