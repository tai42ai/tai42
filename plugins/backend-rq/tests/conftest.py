"""Bind a recording stub app before the backend package is imported.

``tai42_backend_rq`` registers its backend class, tools, and extensions on the
global ``tai42_app`` handle at import time. Binding a stub here (at collection
time, before any test imports the package) captures those registrations for tests
to assert on. The stub also carries the app facets the source reaches at call time
(resource manager, monitoring writer, tool runner); the autouse ``_reset_stub``
fixture resets per-test knobs.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.tools import Tool
from rq import Queue
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus
from rq.results import Result
from tai42_contract.app import tai42_app
from tai42_contract.backend import ScheduleOwnership
from tai42_kit.backend.fork_safety_testing import unshared_compute_pool
from tai42_kit.backend.testing import (
    CountingMonitoring,
    RecordingFireInteractions,
    RecordingWorkerTools,
    StoredTemplates,
    WorkerLifecycle,
)
from tai42_kit.clients.testing import client_ctx_by_class, client_ctx_yielding
from tai42_kit.fork_gate import fork_gate
from tai42_kit.liveness.testing import liveness_file_at
from tai42_kit.ownership.testing import AccessOffOwnership
from tai42_kit.plugins.testing import RecordingBackends, RecordingExtensions

#: The ownership fields every schedule a test stores carries: the one principal's, access control off.
SCHEDULE_OWNERSHIP = ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None)
SCHEDULE_OWNERSHIP_JSON = SCHEDULE_OWNERSHIP.model_dump_json()

#: The ownership fields a listed schedule row carries for :data:`SCHEDULE_OWNERSHIP`.
SCHEDULE_OWNERSHIP_ROW = {
    **SCHEDULE_OWNERSHIP.model_dump(mode="json"),
    "runs_as": None,
    "runs_as_fingerprint": None,
    "transferred_by": None,
    "transferred_at": None,
}


class StubTools(RecordingWorkerTools):
    """The worker's tools, with the held ones a job's record looks up by name."""

    def __init__(self) -> None:
        super().__init__()
        self.held: dict[str, Tool] = {}

    def hold(self, *funcs: Callable[..., Any]) -> None:
        """Hold each function as the tool of its name."""
        self.held.update({func.__name__: Tool.from_function(func) for func in funcs})

    async def has_tool(self, key: str) -> bool:
        return key in self.held

    async def get_tool(self, key: str) -> Tool:
        return self.held[key]


class StubStorage:
    def __init__(self) -> None:
        self.resource_manager = StoredTemplates()


class StubApp:
    def __init__(self) -> None:
        self.ownership = AccessOffOwnership()
        self.tools = StubTools()
        self.extensions = RecordingExtensions()
        self.backends = RecordingBackends()
        self.storage = StubStorage()
        self.monitoring = CountingMonitoring()
        self.lifecycle = WorkerLifecycle()
        self.interactions = RecordingFireInteractions()


stub_app = StubApp()
tai42_app.bind(stub_app)


@pytest.fixture(autouse=True)
def _reset_stub() -> AsyncIterator[None] | Any:
    """Reset per-test stub state (import-time registrations are kept)."""
    stub_app.tools.run_calls.clear()
    stub_app.tools.run_result = None
    stub_app.tools.run_error = None
    stub_app.tools.detached_seen.clear()
    stub_app.tools.bounded_seen.clear()
    stub_app.tools.offloads.clear()
    stub_app.tools.held.clear()
    stub_app.interactions.visit_calls.clear()
    stub_app.interactions.binds.clear()
    stub_app.interactions.parked_contexts.clear()
    stub_app.interactions.fire_identity = None
    stub_app.interactions.park_sentinel = None
    stub_app.monitoring.active.writer.shutdown_calls = 0
    stub_app.monitoring.active.writer.flush_calls = 0
    stub_app.storage.resource_manager.templates.clear()
    return None


@pytest.fixture(autouse=True)
def _reset_process_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the manifest payload env between tests, so an ambient value or one a
    prior test set cannot leak into the next. Set through ``monkeypatch``, which
    restores it when the test ends.
    """
    from tai42_backend_rq.settings import rq_settings

    monkeypatch.delenv(rq_settings().manifest_key, raising=False)


@pytest.fixture(autouse=True)
def _no_worker_address_served(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop, as each test ends, the address a runtime's build with ``--redis-url`` made its process's."""
    from tai42_backend_rq.settings import _WORKER_REDIS_URL_ENV

    monkeypatch.setenv(_WORKER_REDIS_URL_ENV, "")


@pytest.fixture(autouse=True)
def _no_host_loop_handed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test with no host loop handed to the gevent pool's jobs; a gevent runtime's build hands one."""
    from tai42_backend_rq.job_loop import HostLoopJob

    monkeypatch.setattr(HostLoopJob, "_shared_loop", None)


@pytest.fixture(autouse=True)
def _unguarded_fork_gate() -> Iterator[None]:
    """Start each test with no fork guard installed, and drop the one a built worker installs when it ends.

    The guard is process-wide and each test stands for its own process, so a test's forks are
    guarded only by the guard that test installs.
    """
    with fork_gate.without_fork_guard():
        yield


@pytest.fixture(autouse=True)
def _unshared_compute_pool() -> Iterator[None]:
    """Keep the fork guard a test installs from sharing the test session's compute pool.

    Sharing starts a serving thread for the life of the process and points every later fork at this
    process's pool; each test stands for its own process, so one that shares does so in a process
    it forks.
    """
    with unshared_compute_pool():
        yield


@pytest.fixture(autouse=True)
def liveness_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Point the liveness file at a per-test path, so no test reads or writes the default one."""
    with liveness_file_at(tmp_path_factory.mktemp("liveness") / "liveness") as path:
        yield path


@pytest.fixture
def app() -> StubApp:
    return stub_app


# --- Shared fakes ----------------------------------------------------------


class FakeRedisConn:
    """The dedicated connection ``build`` hands the worker runtime, so a test can
    assert ``aclose`` released it."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeRqWorker:
    """An rq worker stand-in carrying only what the runtime touches.

    ``request_stop`` exists precisely so a test can assert it is NEVER called:
    reaching it in the real worker re-binds the process's signal handlers and
    destroys the host's composed chain.
    """

    def __init__(self, name: str = "w1", horse_pid: int = 0) -> None:
        self.name = name
        self.horse_pid = horse_pid
        self._stop_requested = False
        self.stop_requests: list[Any] = []
        self.kills = 0
        self.work_kwargs: dict[str, Any] | None = None
        self.work_thread: threading.Thread | None = None

    def request_stop(self, signum: Any, frame: Any) -> None:
        self.stop_requests.append(signum)

    def kill_horse(self) -> None:
        self.kills += 1

    def work(self, **kwargs: Any) -> None:
        """rq's blocking work loop: runs until the stop flag is set."""
        self.work_kwargs = kwargs
        self.work_thread = threading.current_thread()
        while not self._stop_requested:
            time.sleep(0.005)

    def raise_for_liveness_failure(self) -> None:
        """rq's work loop recorded no failed progress report."""


class FakeAsyncRedis:
    """Minimal async Redis stand-in over in-memory hash/set/zset/list/kv maps."""

    def __init__(
        self,
        hashes: dict[str, dict[Any, Any]] | None = None,
        sets: dict[str, set[Any]] | None = None,
        zsets: dict[str, dict[str, float]] | None = None,
        lists: dict[str, list[Any]] | None = None,
        kv: dict[str, str] | None = None,
    ) -> None:
        self.hashes = hashes or {}
        self.sets = sets or {}
        self.zsets = zsets or {}
        self.lists = lists or {}
        self.kv = kv or {}

    async def hget(self, key: str, field: str) -> Any:
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[Any, Any]:
        return self.hashes.get(key, {})

    async def smembers(self, key: str) -> set[Any]:
        return self.sets.get(key, set())

    async def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        return [(m, s) for m, s in items] if withscores else [m for m, _ in items]

    async def zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(member)

    async def zrem(self, key: str, member: str) -> int:
        zset = self.zsets.get(key, {})
        if member in zset:
            del zset[member]
            return 1
        return 0

    async def lrange(self, key: str, start: int, end: int) -> list[Any]:
        return self.lists.get(key, [])

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            removed += int(self.kv.pop(key, None) is not None)
            removed += int(self.hashes.pop(key, None) is not None)
        return removed

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kv[key] = value

    def scan_iter(self, match: str | None = None) -> Any:
        # ``async for`` consumes an async iterator, so this is a plain method
        # returning an async generator (mirroring the real client).
        keys = [k for k in self.kv if match is None or fnmatch.fnmatch(k, match)]

        async def _gen() -> Any:
            for key in keys:
                yield key

        return _gen()


def _patch_redis(monkeypatch: pytest.MonkeyPatch, redis: Any) -> None:
    """Make ``client_ctx(...)`` inside the schedule store and the inspection yield the fake."""
    from tai42_backend_rq import inspection, schedule_store

    monkeypatch.setattr(schedule_store, "client_ctx", client_ctx_yielding(redis))
    monkeypatch.setattr(inspection, "client_ctx", client_ctx_yielding(redis))


def backend_tools() -> SimpleNamespace:
    """The registered ``backend_*`` tools, each an attribute by its name."""
    import tai42_backend_rq  # noqa: F401  (import-time tool registration)

    return SimpleNamespace(**stub_app.tools.registered)


class _FakeSyncPipeline:
    """Buffered commands over a :class:`FakeSyncRedis`, run and answered in order at ``execute``.

    A fake scheduler built over it writes its own store at once.
    """

    def __init__(self, redis: FakeSyncRedis) -> None:
        self._redis = redis
        self._commands: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> _FakeSyncPipeline:
        return self

    def __exit__(self, *exc: object) -> None:
        self._commands.clear()

    def multi(self) -> None:
        """Start the transaction: every command is buffered already."""

    def _queued(self, name: str, *args: Any) -> _FakeSyncPipeline:
        self._commands.append((name, args))
        return self

    def hget(self, key: str, field: str) -> _FakeSyncPipeline:
        return self._queued("hget", key, field)

    def zadd(self, key: str, mapping: dict[str, float]) -> _FakeSyncPipeline:
        return self._queued("zadd", key, mapping)

    def zrem(self, key: str, member: str) -> _FakeSyncPipeline:
        return self._queued("zrem", key, member)

    def delete(self, key: str) -> _FakeSyncPipeline:
        return self._queued("delete", key)

    def execute(self) -> list[Any]:
        commands, self._commands = self._commands, []
        return [getattr(self._redis, name)(*args) for name, args in commands]


class FakeSyncRedis:
    """Sync stand-in for the paths the scheduler-based tools run off-loop."""

    def __init__(self, kv: dict[str, str] | None = None, zsets: dict[str, dict[str, float]] | None = None) -> None:
        self.kv = kv or {}
        self.zsets = zsets or {}
        self.hashes: dict[str, dict[str, Any]] = {}

    def exists(self, key: str) -> int:
        return int(key in self.kv or key in self.hashes)

    def hget(self, key: str, field: str) -> Any:
        return self.hashes.get(key, {}).get(field)

    def pipeline(self, transaction: bool = True) -> _FakeSyncPipeline:
        return _FakeSyncPipeline(self)

    def transaction(
        self, func: Callable[[_FakeSyncPipeline], Any], *watches: str, value_from_callable: bool = False
    ) -> Any:
        """One attempt: no other writer's change is watched for."""
        pipe = self.pipeline()
        value = func(pipe)
        replies = pipe.execute()
        return value if value_from_callable else replies

    def delete(self, key: str) -> int:
        return int(self.kv.pop(key, None) is not None)

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    def zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(member)

    def zrem(self, key: str, member: str) -> int:
        return int(self.zsets.get(key, {}).pop(member, None) is not None)


class FakeScheduledJob:
    """A job of the rq scheduler: the id, call arguments, description and meta the schedule store reads."""

    def __init__(
        self,
        job_id: str = "sched-1",
        *,
        args: list[Any] | None = None,
        kwargs: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        description: str = "",
    ) -> None:
        self.id = job_id
        self.args = [] if args is None else args
        self.kwargs = {} if kwargs is None else kwargs
        self.meta = {"interval": 60, "ownership": SCHEDULE_OWNERSHIP_JSON} if meta is None else meta
        self.description = description


def echo_schedule_job(
    job_id: str = "sched-1", *, kwargs: dict[str, Any] | None = None, meta: dict[str, Any] | None = None
) -> FakeScheduledJob:
    """A stored schedule firing the ``echo`` tool, ``kwargs`` beside the tool key."""
    from tai42_kit.utils.schedule_subject import SCHEDULE_TARGET_KIND_ARG

    from tai42_backend_rq.settings import rq_settings

    return FakeScheduledJob(
        job_id,
        kwargs={rq_settings().tool_name_arg: "echo", SCHEDULE_TARGET_KIND_ARG: "tool", **(kwargs or {})},
        meta=meta,
    )


def _make_stateful_scheduler(
    store: dict[str, FakeScheduledJob],
    zset: dict[str, float] | None = None,
    enqueued: list[FakeScheduledJob] | None = None,
):
    """Build a fake Scheduler class backed by ``store`` (name -> job).

    ``schedule`` and ``cron`` mirror the real scheduler's create signatures,
    storing the interval seconds or cron string in the job ``meta`` exactly as
    the create path does, so an export reads back what an import wrote. When
    ``zset`` is given, the create/cancel/change-time calls maintain it like the
    real scheduler maintains its scheduled-jobs zset. When ``enqueued`` is given,
    ``run_by_hand`` appends each job it is handed to it.
    """
    times = zset if zset is not None else {}
    run_now = enqueued if enqueued is not None else []

    class FakeJobClass:
        @staticmethod
        def fetch(name, connection=None):
            if name not in store:
                raise NoSuchJobError(name)
            return store[name]

    class FakeScheduler:
        job_class = FakeJobClass

        def __init__(self, queue_name=None, connection=None):
            self.connection = connection

        def __contains__(self, name):
            return name in store

        def cancel(self, name):
            store.pop(name, None)
            times.pop(name, None)

        def get_jobs(self, with_times=False):
            if with_times:
                return ((job, datetime(2030, 1, 1)) for job in list(store.values()))
            return iter(list(store.values()))

        # ``id`` mirrors the rq-scheduler Scheduler.schedule(..., id=...) signature this fake stands in for.
        def schedule(self, *, scheduled_time, func, args, kwargs, id, meta, **rest):  # noqa: A002
            store[id] = FakeScheduledJob(id, args=list(args), kwargs=dict(kwargs), meta=dict(meta))
            times[id] = scheduled_time.timestamp()
            return store[id]

        def change_execution_time(self, job, date_time):
            if job.id not in times:
                raise ValueError("Job not in scheduled jobs queue")
            times[job.id] = date_time.timestamp()

        def run_by_hand(self, job):
            run_now.append(job)

    return FakeScheduler


def scheduler_factory(scheduler_cls: Callable[..., Any]) -> Callable[[Any], Any]:
    """A stand-in for ``scheduler_for``: builds ``scheduler_cls`` over the given connection."""

    def _factory(connection: Any) -> Any:
        return scheduler_cls(queue_name="default", connection=connection)

    return _factory


def bind_stored_schedules(monkeypatch: pytest.MonkeyPatch, store: dict[str, FakeScheduledJob]) -> dict[str, float]:
    """Serve ``store`` through a stateful scheduler and a sync Redis sharing one scheduled-jobs zset; returns it."""
    from tai42_backend_rq import schedule_store, schedules
    from tai42_backend_rq.settings import rq_settings

    zset: dict[str, float] = dict.fromkeys(store, 1.0)
    build_scheduler = scheduler_factory(_make_stateful_scheduler(store, zset))
    for module in (schedule_store, schedules):
        monkeypatch.setattr(module, "scheduler_for", build_scheduler)
    _patch_redis(monkeypatch, FakeSyncRedis(zsets={rq_settings().rq_scheduler_zset: zset}))
    return zset


@pytest.fixture
def rq_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """One fakeredis server behind both pooled clients the inspection leases, plus a sync client on it."""
    import fakeredis
    from tai42_kit.clients.impl.redis import RedisClient, SyncRedisClient

    from tai42_backend_rq import inspection

    server = fakeredis.FakeServer()
    clients = {
        RedisClient: fakeredis.FakeAsyncRedis(server=server),
        SyncRedisClient: fakeredis.FakeRedis(server=server),
    }

    monkeypatch.setattr(inspection, "client_ctx", client_ctx_by_class(clients))
    return clients[SyncRedisClient]


@pytest.fixture
def redis(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """An in-memory Redis the task door enqueues into, under the default settings queue."""
    import fakeredis
    from tai42_kit.settings import reset_all_settings

    from tai42_backend_rq import task_door

    monkeypatch.delenv("RQ_QUEUE_NAME", raising=False)
    reset_all_settings()
    conn = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer())
    monkeypatch.setattr(task_door, "client_ctx", client_ctx_yielding(conn))
    try:
        yield conn
    finally:
        reset_all_settings()


# -- RQ jobs put into each state the way RQ itself records it ---------------------------

#: Seconds a result written by these builders stays readable.
_RESULT_TTL = 60


def queued_job(conn: Any) -> Job:
    """A job enqueued on ``conn`` and not yet claimed."""
    from tai42_backend_rq.settings import rq_settings

    return Queue(rq_settings().queue_name, connection=conn).enqueue("os.getpid")


def job_in(conn: Any, status: JobStatus) -> Job:
    """A queued job whose stored status is ``status``, with no result written."""
    job = queued_job(conn)
    job.set_status(status)
    return job


def finish(job: Job, value: Any) -> None:
    """Record a successful run of ``job`` returning ``value``."""
    Result.create(job, Result.Type.SUCCESSFUL, ttl=_RESULT_TTL, return_value=value)
    job.set_status(JobStatus.FINISHED)


def finished_job(conn: Any, value: Any) -> Job:
    """A job whose one run returned ``value``."""
    job = queued_job(conn)
    finish(job, value)
    return job


def finished_job_result_gone(conn: Any) -> Job:
    """A finished job whose stored results RQ no longer holds (as once their ttl has passed)."""
    job = finished_job(conn, "dropped")
    Result.delete_all(job)
    return job


def failed_job(conn: Any, exc_string: str) -> Job:
    """A job whose run failed with the traceback text ``exc_string``."""
    job = queued_job(conn)
    Result.create_failure(job, ttl=_RESULT_TTL, exc_string=exc_string)
    job.set_status(JobStatus.FAILED)
    return job


def perform_tool_job(**kwargs: Any) -> Any:
    """Run ``tool_execution`` over ``kwargs`` as a worker performs its job, the job current; what it returned."""
    import fakeredis

    from tai42_backend_rq.job_loop import PrivateLoopJob
    from tai42_backend_rq.tasks import tool_execution

    connection = fakeredis.FakeRedis(server=fakeredis.FakeServer())
    return PrivateLoopJob.create(tool_execution, kwargs=kwargs, connection=connection).perform()


def count_job_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the id of every job read (each ``Job.refresh``) from now on."""
    reads: list[str] = []
    refresh = Job.refresh

    def _counting_refresh(self: Job) -> None:
        reads.append(self.id)
        refresh(self)

    monkeypatch.setattr(Job, "refresh", _counting_refresh)
    return reads


async def cancel_mid_wait(wait: Awaitable[Any], reads: list[str]) -> None:
    """Start ``wait``, cancel it once it has read the job twice, and check no read starts afterwards."""
    task = asyncio.ensure_future(wait)
    while len(reads) < 2:
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    reads_at_cancel = len(reads)
    await asyncio.sleep(1)
    assert len(reads) == reads_at_cancel


# -- The live Redis of the ``integration`` tests ---------------------------------------------------

_LIVE_REDIS_ENV = "TAI_TEST_RQ_REDIS"


@pytest.fixture
def live_redis() -> str:
    """The live Redis URL ``TAI_TEST_RQ_REDIS`` names; fails the calling test, naming the variable, when it is unset."""
    url = os.environ.get(_LIVE_REDIS_ENV, "")
    if not url:
        pytest.fail(
            f"{_LIVE_REDIS_ENV} is not set: this integration test runs against the live Redis it names (a real rq "
            "worker, no fake); deselect it with -m 'not integration'",
            pytrace=False,
        )
    return url
