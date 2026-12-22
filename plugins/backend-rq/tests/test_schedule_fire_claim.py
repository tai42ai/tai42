"""A fire is decided on the schedule as it stands: an act that lands before the fire's transaction wins.

Each act is the store's own, placed between the beat's load of a due schedule and its fire, and again between
the fire's reads and its commit; and a beat pass is placed after every command an act writes with. The beat's
pass is rq-scheduler's own ``enqueue_jobs``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from redis import ConnectionError as RedisConnectionError
from redis import Redis
from redis.client import Pipeline
from rq import Queue
from rq.job import Job
from tai42_contract.backend import IntervalCadence, ScheduleRecord
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_backend_rq import schedule_store
from tai42_backend_rq.fire_scheduler import FireScheduler
from tai42_backend_rq.schedule_store import RqScheduleStore
from tai42_backend_rq.schedules import scheduler_for
from tai42_backend_rq.settings import rq_settings

from .conftest import SCHEDULE_OWNERSHIP

# rq-scheduler 0.14.0 reads the clock and its scores through the deprecated ``utcnow`` and ``utcfromtimestamp``.
pytestmark = pytest.mark.filterwarnings("ignore:datetime.datetime.utc:DeprecationWarning")

_SCHEDULE = "nightly"

type _Act = Callable[[RqScheduleStore], Awaitable[Any]]


@pytest.fixture
def store(rq_server: Any, monkeypatch: pytest.MonkeyPatch) -> RqScheduleStore:
    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(rq_server))
    return RqScheduleStore()


async def _write(store: RqScheduleStore, name: str = _SCHEDULE, *, every: float = 3600, tool: str = "echo") -> None:
    await store.write(
        ScheduleRecord(
            name=name,
            target_kind="tool",
            target_name=tool,
            cadence=IntervalCadence(every=every),
            paused=False,
            ownership=SCHEDULE_OWNERSHIP,
        )
    )


async def _overdue(store: RqScheduleStore, name: str = _SCHEDULE, *, seconds: float = 30) -> None:
    """A stored hourly schedule whose next run came ``seconds`` ago."""
    await _write(store, name)
    await store.update(name, cadence=None, next_run_at_ts=time.time() - seconds)


async def _beat_pass(conn: Any) -> None:
    """One pass of the beat, off the loop so that an act placed in it runs the store's own coroutine."""
    await asyncio.to_thread(scheduler_for(conn).enqueue_jobs)


def _fired(conn: Any) -> list[str]:
    """The tool of each fire on the queue."""
    ids = Queue(rq_settings().queue_name, connection=conn).job_ids
    return [Job.fetch(job_id, connection=conn).kwargs[rq_settings().tool_name_arg] for job_id in ids]


async def _next_run_in(store: RqScheduleStore, name: str = _SCHEDULE) -> float:
    """The seconds from now to the schedule's next run, as the list shows it."""
    (listed,) = [stored for stored in await store.read_all() if stored.name == name]
    assert listed.next_run_at_ts is not None
    return listed.next_run_at_ts - time.time()


def _place(monkeypatch: pytest.MonkeyPatch, step: str, act: Callable[[], Awaitable[Any]]) -> None:
    """Run ``act`` once in the beat's next fire: before its transaction (``loaded``) or before its commit (``read``)."""
    pending = [act]

    def run_act() -> None:
        if pending:
            asyncio.run(_awaited(pending.pop()))

    enqueue_job, queue_fire = FireScheduler.enqueue_job, FireScheduler._queue_fire

    def loaded(self: FireScheduler, job: Any) -> None:
        run_act()
        enqueue_job(self, job)

    def read(self: FireScheduler, job: Any, **options: Any) -> None:
        queue_fire(self, job, **options)
        run_act()

    if step == "loaded":
        monkeypatch.setattr(FireScheduler, "enqueue_job", loaded)
    else:
        monkeypatch.setattr(FireScheduler, "_queue_fire", read)


async def _with_a_beat_pass_after_every_write(
    monkeypatch: pytest.MonkeyPatch, conn: Any, act: Callable[[], Awaitable[Any]]
) -> list[str]:
    """Run ``act`` with a beat pass after every command it writes with; the commands a pass followed.

    A pass after one of its reads is a fire that lands before the act.
    """
    followed: list[str] = []
    beating: list[bool] = []

    def beat(command: str) -> None:
        if beating or command in {"ZSCORE", "HGETALL"}:
            return
        beating.append(True)
        try:
            scheduler_for(conn).enqueue_jobs()
        finally:
            beating.clear()
        followed.append(command)

    execute_command, execute = Redis.execute_command, Pipeline.execute

    def command_then_beat(self: Any, *args: Any, **options: Any) -> Any:
        answer = execute_command(self, *args, **options)
        beat(args[0])
        return answer

    def commit_then_beat(self: Any, *args: Any, **options: Any) -> Any:
        answer = execute(self, *args, **options)
        beat("EXEC")
        return answer

    with monkeypatch.context() as placed:
        placed.setattr(Redis, "execute_command", command_then_beat)
        placed.setattr(Pipeline, "execute", commit_then_beat)
        await act()
    return followed


async def _awaited(act: Callable[[], Awaitable[Any]]) -> None:
    await act()


async def _next_run_set(store: RqScheduleStore) -> None:
    await store.update(_SCHEDULE, cadence=None, next_run_at_ts=time.time() + 100)


async def _new_cadence(store: RqScheduleStore) -> None:
    await store.update(_SCHEDULE, cadence=IntervalCadence(every=600), next_run_at_ts=None)


async def _replaced(store: RqScheduleStore) -> None:
    await _write(store, every=600, tool="report")


_STEPS = pytest.mark.parametrize("step", ["loaded", "read"])


@_STEPS
@pytest.mark.parametrize(
    ("act", "ahead", "tool"),
    [(_next_run_set, 100, "echo"), (_new_cadence, 600, "echo"), (_replaced, 600, "report")],
    ids=["next-run-set", "new-cadence", "replaced"],
)
async def test_an_act_that_lands_in_a_fire_wins_and_its_run_is_queued_once_when_due(
    rq_server: Any,
    store: RqScheduleStore,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    act: _Act,
    ahead: float,
    tool: str,
) -> None:
    await _overdue(store)
    _place(monkeypatch, step, lambda: act(store))

    await _beat_pass(rq_server)

    assert _fired(rq_server) == []
    assert await _next_run_in(store) == pytest.approx(ahead, abs=5)

    await store.update(_SCHEDULE, cadence=None, next_run_at_ts=time.time() - 1)
    await _beat_pass(rq_server)
    await _beat_pass(rq_server)
    assert _fired(rq_server) == [tool]


@_STEPS
async def test_a_delete_that_lands_in_a_fire_queues_nothing_and_leaves_nothing(
    rq_server: Any, store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    await _overdue(store)
    _place(monkeypatch, step, lambda: store.delete(_SCHEDULE))

    await _beat_pass(rq_server)

    assert _fired(rq_server) == []
    assert await store.read_all() == []
    assert await store.exists(_SCHEDULE) is False
    assert rq_server.exists(rq_settings().rq_job_key(_SCHEDULE)) == 0


@pytest.mark.parametrize(
    ("act", "tool"), [(_replaced, "report"), (_new_cadence, "echo")], ids=["replaced", "new-cadence"]
)
async def test_a_beat_pass_between_an_act_s_writes_never_fires_at_the_old_next_run(
    rq_server: Any, store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch, act: _Act, tool: str
) -> None:
    await _overdue(store)

    assert await _with_a_beat_pass_after_every_write(monkeypatch, rq_server, lambda: act(store))

    assert _fired(rq_server) == []
    assert await _next_run_in(store) == pytest.approx(600, abs=5)

    await store.update(_SCHEDULE, cadence=None, next_run_at_ts=time.time() - 1)
    await _beat_pass(rq_server)
    await _beat_pass(rq_server)
    assert _fired(rq_server) == [tool]


async def test_a_new_cadence_whose_write_fails_leaves_the_schedule_as_it_was(
    store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write(store)
    before = await store.read_all()

    def dropped(job: Job, *args: Any, **options: Any) -> None:
        raise RedisConnectionError("dropped")

    monkeypatch.setattr(Job, "save", dropped)

    with pytest.raises(RedisConnectionError, match="dropped"):
        await _new_cadence(store)
    assert await store.read_all() == before


async def test_a_new_cadence_at_the_overdue_run_s_own_time_is_what_the_fire_is_decided_on(
    rq_server: Any, store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The act leaves the schedule's score as it was, and the fire is still decided again."""
    await _overdue(store)
    ((_, overdue_at),) = rq_server.zrange(rq_settings().rq_scheduler_zset, 0, -1, withscores=True)
    _place(
        monkeypatch,
        "read",
        lambda: store.update(_SCHEDULE, cadence=IntervalCadence(every=600), next_run_at_ts=overdue_at),
    )

    await _beat_pass(rq_server)

    assert _fired(rq_server) == ["echo"]
    assert await _next_run_in(store) == pytest.approx(600, abs=5)


async def test_an_act_on_another_schedule_in_a_fire_leaves_the_fire_queued_once(
    rq_server: Any, store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _overdue(store, "first", seconds=60)
    await _overdue(store)
    _place(monkeypatch, "read", lambda: _next_run_set(store))

    await _beat_pass(rq_server)

    assert _fired(rq_server) == ["echo"]
    assert await _next_run_in(store, "first") == pytest.approx(3600, abs=5)
    assert await _next_run_in(store) == pytest.approx(100, abs=5)


async def test_a_schedule_whose_job_is_gone_queues_nothing(
    rq_server: Any, store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _overdue(store)

    async def job_gone() -> None:
        rq_server.delete(rq_settings().rq_job_key(_SCHEDULE))

    _place(monkeypatch, "loaded", job_gone)

    await _beat_pass(rq_server)

    assert _fired(rq_server) == []
    assert rq_server.exists(rq_settings().rq_job_key(_SCHEDULE)) == 0


async def test_an_overdue_schedule_is_fired_by_one_pass_and_re_armed_one_interval_on(
    rq_server: Any, store: RqScheduleStore
) -> None:
    await _overdue(store)

    await _beat_pass(rq_server)

    assert _fired(rq_server) == ["echo"]
    assert await _next_run_in(store) == pytest.approx(3600, abs=5)
    await _beat_pass(rq_server)
    assert _fired(rq_server) == ["echo"]


async def test_a_replace_writes_the_job_and_its_run_in_one_transaction(
    store: RqScheduleStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _write(store)
    transactions: list[list[str]] = []
    execute = Pipeline._execute_transaction

    def recorded(self: Any, connection: Any, commands: Any, raise_on_error: bool) -> Any:
        transactions.append([args[0] for args, _ in commands])
        return execute(self, connection, commands, raise_on_error)

    monkeypatch.setattr(Pipeline, "_execute_transaction", recorded)

    await _write(store, every=600, tool="report")

    assert transactions == [["ZREM", "HSET", "ZADD"]]
