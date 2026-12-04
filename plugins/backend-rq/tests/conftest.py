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
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from redis import Redis
from rq import Queue
from rq.exceptions import NoSuchJobError
from rq.job import Job, JobStatus
from rq.results import Result
from tai42_contract.access_control import caller_may_read_secrets
from tai42_contract.app import tai42_app
from tai42_contract.interactions import VisitOutcome
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import run_bound
from tai42_kit.utils.state_context import current_state_context


class RecordingTools:
    """Records ``@tai42_app.tools.tool`` registrations and ``run_tool`` calls."""

    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}
        self.tags: dict[str, set[str]] = {}
        self.run_calls: list[tuple[str, dict[str, Any]]] = []
        self.run_result: Any = None
        self.run_error: Exception | None = None
        # The detached flag observed inside each call — a worker execution has no
        # live caller, so the tool must run detached and the turn budget be skipped.
        self.detached_seen: list[bool] = []
        # The bounded flag observed inside each call — a worker execution runs under its job budget.
        self.bounded_seen: list[bool] = []
        # The ``offload_sync`` value each call received — a worker execution runs a
        # blocking sync tool off the shared event loop.
        self.offloads: list[bool] = []
        # The secret-read capability observed inside each call — a worker binds it to
        # the gate state (OFF -> True, ON -> False) since no HTTP request does.
        self.secret_capability_seen: list[bool] = []

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        tags = kwargs.get("tags", set())
        if len(args) == 1 and callable(args[0]) and not kwargs:
            self.registered[args[0].__name__] = args[0]
            self.tags[args[0].__name__] = tags
            return args[0]

        def decorator(func: Any) -> Any:
            self.registered[func.__name__] = func
            self.tags[func.__name__] = tags
            return func

        return decorator

    async def run_tool(
        self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, extras: dict[str, Any] | None = None
    ) -> Any:
        self.run_calls.append((key, arguments))
        self.detached_seen.append(in_detached_run())
        self.bounded_seen.append(run_bound() is not None)
        self.offloads.append(offload_sync)
        self.secret_capability_seen.append(caller_may_read_secrets())
        if self.run_error is not None:
            raise self.run_error
        return self.run_result


class RecordingExtensions:
    """Records ``@tai42_app.extensions.extension`` registrations and keeps each factory by name."""

    def __init__(self) -> None:
        self.registered: list[tuple[str | None, Any]] = []
        self.factories: dict[str, Any] = {}

    def extension(self, f: Any = None, *, kind: Any, name: str | None = None) -> Any:
        def decorator(func: Any) -> Any:
            self.registered.append((name or func.__name__, kind))
            self.factories[name or func.__name__] = func
            return func

        return decorator(f) if f is not None else decorator


class RecordingBackends:
    """Records ``@tai42_app.backends.register_backend`` registrations."""

    def __init__(self) -> None:
        self.registered: list[type] = []

    def register_backend(self, cls: type | None = None) -> Any:
        def decorator(inner: type) -> type:
            self.registered.append(inner)
            return inner

        return decorator(cls) if cls is not None else decorator


class StubResourceManager:
    """Mirrors ``ResourceManager.render_templated_text``: inline ``content`` renders to
    itself, a stored ``id`` resolves through this double's own template map, and a
    missing id — or the by-construction-impossible no-source text — raises loudly
    instead of silently rendering empty."""

    def __init__(self) -> None:
        self.templates: dict[str, str] = {}

    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        if text.content is not None:
            return text.content
        if text.id is None:
            raise ValueError("a templated text sets exactly one of 'content' or 'id'; neither was supplied")
        if text.id not in self.templates:
            raise TemplateNotFoundError(f"references stored id {text.id!r}, which could not be fetched: not stored")
        return self.templates[text.id]


class StubStorage:
    def __init__(self) -> None:
        self.resource_manager = StubResourceManager()


class StubWriter:
    def __init__(self) -> None:
        self.shutdown_calls = 0
        self.flush_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def flush(self) -> None:
        self.flush_calls += 1


class StubMonitoringBackend:
    def __init__(self) -> None:
        self.writer = StubWriter()


class StubMonitoring:
    def __init__(self) -> None:
        self.active = StubMonitoringBackend()


class StubLifecycle:
    """The app double is always ready, so ``wait_until_ready`` resolves at once —
    the readiness gate the shared launch base awaits before a consuming runtime
    starts. ``waiting_on_fleet`` is set inside a ``waiting_on_fleet_work`` span and
    ``fleet_waits`` counts the spans. ``admitted_job`` admits nothing: no serving
    generation counts the stub's jobs."""

    def __init__(self) -> None:
        self.fleet_waits = 0
        self.waiting_on_fleet = False

    async def wait_until_ready(self) -> None:
        return None

    @asynccontextmanager
    async def waiting_on_fleet_work(self) -> AsyncIterator[None]:
        self.fleet_waits += 1
        self.waiting_on_fleet = True
        try:
            yield
        finally:
            self.waiting_on_fleet = False

    @contextmanager
    def admitted_job(self) -> Iterator[None]:
        yield


class RecordingInteractions:
    """Records the schedule-door drive ``backend_fire`` enters for a job carrying door signals.

    ``visit`` runs the start callable (so the tool runs under the deposited ``schedule`` context) and
    reports a result; with ``park_sentinel`` set it reports a caller-ask park instead, so a follow-up
    whose tool asks hands back the re-park sentinel rather than a value.
    """

    def __init__(self) -> None:
        self.visit_calls: list[SimpleNamespace] = []
        self.binds: list[tuple[str, str]] = []
        self.parked_contexts: list[Any] = []
        self.fire_identity: tuple[str, str] | None = None
        self.park_sentinel: Any = None

    def current_fire_identity(self) -> tuple[str, str] | None:
        return self.fire_identity

    async def list_parked_for(self, context: Any) -> list[Any]:
        self.parked_contexts.append(context)
        return []

    async def visit(
        self,
        *,
        target_name: str,
        cancel: list[str],
        resume: list[Any],
        start: Any,
        extras: dict[str, Any],
        state_binding: Any,
        receives_outcome: bool,
    ) -> VisitOutcome:
        result = await start(extras) if start is not None else None
        self.visit_calls.append(
            SimpleNamespace(
                target_name=target_name,
                cancel=list(cancel),
                resume=list(resume),
                started=start is not None,
                extras=dict(extras),
                state_binding=state_binding,
                receives_outcome=receives_outcome,
                context=current_state_context(),
            )
        )
        if self.park_sentinel is not None:
            return VisitOutcome(action="started", kind="asks", suspended=self.park_sentinel)
        return VisitOutcome(
            action="started" if start is not None else "none",
            kind="result" if start is not None else "none",
            result=result,
        )

    def bound_execution_identity_for_fire(self, user_id: str, fingerprint: str) -> Any:
        self.binds.append((user_id, fingerprint))

        @asynccontextmanager
        async def _cm() -> AsyncIterator[None]:
            yield

        return _cm()


class StubApp:
    def __init__(self) -> None:
        self.tools = RecordingTools()
        self.extensions = RecordingExtensions()
        self.backends = RecordingBackends()
        self.storage = StubStorage()
        self.monitoring = StubMonitoring()
        self.lifecycle = StubLifecycle()
        self.interactions = RecordingInteractions()


stub_app = StubApp()
tai42_app.bind(stub_app)


@pytest.fixture(autouse=True)
def _gate_state_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh kit gate state per test, declared enabled — what the skeleton hands the kit at boot."""
    from tai42_kit.registry import StagedSlot
    from tai42_kit.utils import worker_secret_capability as capability_module

    monkeypatch.setattr(capability_module, "_GATE_STATE", StagedSlot())
    capability_module.set_access_control_gate_state(True)


@pytest.fixture
def access_control() -> Callable[[bool], None]:
    """Declare the access-control gate state to the kit for a test, as the gate's owner does."""
    from tai42_kit.utils.worker_secret_capability import set_access_control_gate_state

    return set_access_control_gate_state


@pytest.fixture(autouse=True)
def _reset_stub() -> AsyncIterator[None] | Any:
    """Reset per-test stub state (import-time registrations are kept)."""
    stub_app.tools.run_calls.clear()
    stub_app.tools.run_result = None
    stub_app.tools.run_error = None
    stub_app.tools.detached_seen.clear()
    stub_app.tools.bounded_seen.clear()
    stub_app.tools.offloads.clear()
    stub_app.tools.secret_capability_seen.clear()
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
def _no_host_loop_handed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test with no host loop handed to the gevent pool's jobs; a gevent runtime's build hands one."""
    from tai42_backend_rq.job_loop import HostLoopJob

    monkeypatch.setattr(HostLoopJob, "_shared_loop", None)


@pytest.fixture(autouse=True)
def _unguarded_fork_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test with no fork guard installed, and drop the one a built worker installs when it ends.

    The guard is process-wide and each test stands for its own process, so a test's forks are
    guarded only by the guard that test installs.
    """
    from tai42_kit.fork_gate import fork_gate

    monkeypatch.setattr(fork_gate._fork_hooks, "guard", None)


@pytest.fixture(autouse=True)
def _unshared_compute_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the fork guard a test installs from sharing the test session's compute pool.

    Sharing starts a serving thread for the life of the process and points every later fork at this
    process's pool; each test stands for its own process, so one that shares does so in a process
    it forks.
    """
    from tai42_kit.backend import fork_safety

    monkeypatch.setattr(fork_safety, "share_compute_pool", lambda: None)


@pytest.fixture(autouse=True)
def liveness_path(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Point the liveness file at a per-test path, so no test reads or writes the default one."""
    from tai42_kit.liveness import backend_liveness_settings

    path = tmp_path_factory.mktemp("liveness") / "liveness"
    monkeypatch.setenv("TAI_BACKEND_LIVENESS_PATH", str(path))
    backend_liveness_settings.cache_clear()
    yield path
    backend_liveness_settings.cache_clear()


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


def make_client_ctx(client: Any) -> Callable[..., Any]:
    """A ``client_ctx``-shaped factory that always yields ``client``."""

    @asynccontextmanager
    async def _ctx(client_cls: Any, settings: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        yield client

    return _ctx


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

    monkeypatch.setattr(schedule_store, "client_ctx", make_client_ctx(redis))
    monkeypatch.setattr(inspection, "client_ctx", make_client_ctx(redis))


def backend_tools() -> SimpleNamespace:
    """The registered ``backend_*`` tools, each an attribute by its name."""
    import tai42_backend_rq  # noqa: F401  (import-time tool registration)

    return SimpleNamespace(**stub_app.tools.registered)


class FakeSyncRedis:
    """Sync stand-in for the paths the scheduler-based tools run off-loop."""

    def __init__(self, kv: dict[str, str] | None = None, zsets: dict[str, dict[str, float]] | None = None) -> None:
        self.kv = kv or {}
        self.zsets = zsets or {}

    def exists(self, key: str) -> int:
        return int(key in self.kv)

    def delete(self, key: str) -> int:
        return int(self.kv.pop(key, None) is not None)

    def zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(member)

    def zrem(self, key: str, member: str) -> int:
        return int(self.zsets.get(key, {}).pop(member, None) is not None)


class FakeJob:
    def __init__(self, meta: dict[str, Any] | None = None, args: list | None = None, kwargs: dict | None = None):
        self.meta = {"interval": 60} if meta is None else meta
        self.args = args or []
        self.kwargs = kwargs or {}
        self.enqueued_at = None


class _StatefulScheduledJob:
    """A stored scheduled job carrying the fields the export tool reads."""

    def __init__(self, job_id, func_name, args, kwargs, meta):
        self.id = job_id
        self.func_name = func_name
        self.args = args
        self.kwargs = kwargs
        self.meta = meta
        self.enqueued_at = None


# Fixed stand-in for "the next time the cron fires" (the fake cannot evaluate
# a cron expression).
_FAKE_CRON_NEXT_TS = datetime(2032, 1, 1, tzinfo=UTC).timestamp()


def _make_stateful_scheduler(store: dict[str, _StatefulScheduledJob], zset: dict[str, float] | None = None):
    """Build a fake Scheduler class backed by ``store`` (name -> job).

    ``schedule`` and ``cron`` mirror the real scheduler's create signatures,
    storing the interval seconds or cron string in the job ``meta`` exactly as
    the create path does, so an export reads back what an import wrote. When
    ``zset`` is given, the create/cancel/change-time calls maintain it like the
    real scheduler maintains its scheduled-jobs zset.
    """
    times = zset if zset is not None else {}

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
                return [(job, datetime(2030, 1, 1)) for job in store.values()]
            return list(store.values())

        # ``id`` mirrors the rq-scheduler Scheduler.schedule(..., id=...) signature this fake stands in for.
        def schedule(self, *, scheduled_time, func, args, kwargs, interval, id, meta, **rest):  # noqa: A002
            store[id] = _StatefulScheduledJob(
                id,
                getattr(func, "__name__", "tool_execution"),
                list(args),
                dict(kwargs),
                dict(meta),
            )
            times[id] = scheduled_time.timestamp()

        # ``id`` mirrors the rq-scheduler Scheduler.cron(..., id=...) signature this fake stands in for.
        def cron(self, cron_string, *, func, args, kwargs, id, meta, **rest):  # noqa: A002
            store[id] = _StatefulScheduledJob(
                id,
                getattr(func, "__name__", "tool_execution"),
                list(args),
                dict(kwargs),
                dict(meta),
            )
            times[id] = _FAKE_CRON_NEXT_TS

        def change_execution_time(self, job, date_time):
            if job.id not in times:
                raise ValueError("Job not in scheduled jobs queue")
            times[job.id] = date_time.timestamp()

    return FakeScheduler


def scheduler_factory(scheduler_cls: Callable[..., Any]) -> Callable[[Any], Any]:
    """A stand-in for ``scheduler_for``: builds ``scheduler_cls`` over the given connection."""

    def _factory(connection: Any) -> Any:
        return scheduler_cls(queue_name="default", connection=connection)

    return _factory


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

    @asynccontextmanager
    async def _ctx(client_cls: Any, settings: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        yield clients[client_cls]

    monkeypatch.setattr(inspection, "client_ctx", _ctx)
    return clients[SyncRedisClient]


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


# -- The real Redis of the live tests ---------------------------------------------------

#: The real Redis the live tests run against; set ``TAI_TEST_RQ_REDIS`` to run them.
LIVE_REDIS_URL = os.environ.get("TAI_TEST_RQ_REDIS", "redis://localhost:6379/15")


def _redis_reachable(url: str) -> bool:
    try:
        Redis.from_url(url).ping()
    except Exception:
        return False
    return True


#: Skips a live test when no Redis answers at :data:`LIVE_REDIS_URL`.
needs_live_redis = pytest.mark.skipif(
    not _redis_reachable(LIVE_REDIS_URL), reason=f"no Redis reachable at {LIVE_REDIS_URL}"
)
