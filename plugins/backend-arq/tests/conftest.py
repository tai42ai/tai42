"""Bind a recording stub app to the ``tai42_app`` handle before the plugin is
imported, and provide the shared in-memory Redis fakes.

The plugin registers its backend, tools, extensions, and lifecycle hooks through
``tai42_app`` at import time. Binding the stub here (at collection time, before
any test imports the plugin) captures those registrations so tests can assert on
them and call the registered functions directly.
"""

from __future__ import annotations

import asyncio
import fnmatch
import importlib
import itertools
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from arq.constants import job_key_prefix
from fakeredis import TcpFakeServer
from tai42_contract.app import tai42_app
from tai42_contract.backend import ScheduleOwnership
from tai42_kit.backend.testing import (
    CountingMonitoring,
    RecordingFireInteractions,
    RecordingWorkerTools,
    StoredTemplates,
    WorkerLifecycle,
)
from tai42_kit.fork_gate import fork_gate
from tai42_kit.liveness.testing import liveness_file_at
from tai42_kit.ownership.testing import AccessOffOwnership
from tai42_kit.plugins.testing import RecordingBackends, RecordingExtensions
from tai42_kit.settings import reset_all_settings

# -- The recording stub app ------------------------------------------------------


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


class StubAdmin:
    """Records every admin-primitive call and answers with canned results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def update(self, manifest: Any) -> None:
        self.calls.append(("update", (manifest,)))

    async def reload_mcp(self, title: str) -> dict[str, Any]:
        self.calls.append(("reload_mcp", (title,)))
        return {"title": title, "status": "ok"}

    async def deregister_mcp(self, title: str) -> dict[str, Any]:
        self.calls.append(("deregister_mcp", (title,)))
        return {"title": title, "status": "absent"}

    async def run_tool_reload(self, kind: str, action: str, name: str) -> dict[str, Any]:
        self.calls.append(("run_tool_reload", (kind, action, name)))
        return {"kind": kind, "action": action, "name": name, "status": "ok"}

    async def reload_config(self) -> dict[str, Any]:
        self.calls.append(("reload_config", ()))
        return {"status": "ok", "env_keys": 3}

    async def reload_failed_mcps(self) -> list[dict[str, Any]]:
        self.calls.append(("reload_failed_mcps", ()))
        return [{"title": "srv", "status": "ok"}]

    def list_failed_mcps(self) -> list[dict[str, Any]]:
        self.calls.append(("list_failed_mcps", ()))
        return [{"title": "srv", "status": "unavailable"}]


class StubStorage:
    def __init__(self) -> None:
        self.resource_manager = StoredTemplates()


class StubApp:
    def __init__(self) -> None:
        self.ownership = AccessOffOwnership()
        self.tools = RecordingWorkerTools()
        #: What the tools' runs answer through, and the record of each run awaited on it; one per test.
        self.tool_reply = AsyncMock(return_value=None)
        self.extensions = RecordingExtensions()
        self.backends = RecordingBackends()
        self.lifecycle = WorkerLifecycle()
        self.admin = StubAdmin()
        self.interactions = RecordingFireInteractions()
        self.storage = StubStorage()
        self.monitoring = CountingMonitoring()


_stub_app = StubApp()
tai42_app.bind(_stub_app)

# Imported AFTER the bind so every import-time registration lands in the stub.
importlib.import_module("tai42_backend_arq")


@pytest.fixture(autouse=True)
def liveness_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Point the liveness file at a per-test path, so no test reads or writes the default one."""
    with liveness_file_at(tmp_path_factory.mktemp("liveness") / "liveness") as path:
        yield path


@pytest.fixture
def stub_app() -> StubApp:
    return _stub_app


def backend_tools() -> SimpleNamespace:
    """The registered ``backend_*`` tools, each an attribute by its name."""
    return SimpleNamespace(**_stub_app.tools.registered)


@pytest.fixture(autouse=True)
def _unguarded_fork_gate() -> Iterator[None]:
    """Start each test with no fork guard installed, and drop the one a built worker installs when it ends.

    The guard is process-wide and each test stands for its own process, so a test's forks are
    guarded only by the guard that test installs.
    """
    with fork_gate.without_fork_guard():
        yield


@pytest.fixture(autouse=True)
def _reset_stub_run_tool() -> None:
    _stub_app.tools.reply = _stub_app.tool_reply = AsyncMock(return_value=None)
    _stub_app.tools.detached_seen.clear()
    _stub_app.tools.bounded_seen.clear()
    _stub_app.tools.offloads.clear()
    _stub_app.interactions.visit_calls.clear()
    _stub_app.interactions.binds.clear()
    _stub_app.interactions.parked_contexts.clear()
    _stub_app.interactions.fire_identity = None
    _stub_app.interactions.park_sentinel = None
    _stub_app.storage.resource_manager.templates.clear()
    _stub_app.admin.calls.clear()
    # A fresh, pre-set boot-ready latch per test: the stub app is process-global,
    # so a reused Event would stay bound to a prior test's (closed) loop.
    _stub_app.lifecycle.ready = asyncio.Event()
    _stub_app.lifecycle.ready.set()


@pytest.fixture(autouse=True)
def _no_worker_address_served(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop, as each test ends, the address a runtime's build with ``--redis-url`` made its process's."""
    from tai42_kit.backend.worker_address import WORKER_URL_ENV

    monkeypatch.setenv(WORKER_URL_ENV, "")


# -- In-memory Redis fakes ---------------------------------------------------------


class FakeRedis:
    """In-memory stand-in for the arq Redis handle.

    Supports the surface the schedule tools and ``safe_schedule_transition``
    touch: ``scan_iter``, ``hgetall``, ``hset``, ``hdel``, ``exists``,
    ``delete``, ``set``, ``lock`` and ``enqueue_job``. Hash fields are stored as
    bytes to mirror redis-py's decode-less responses.
    """

    def __init__(self) -> None:
        self._store: dict[str, dict[bytes, bytes]] = {}
        self._kv: dict[str, str] = {}
        self._job_ids = (f"job-{n}" for n in itertools.count())
        self.enqueued: list[tuple[Any, ...]] = []
        self.enqueued_opts: list[dict[str, Any]] = []

    @staticmethod
    def _skey(key: Any) -> str:
        return key.decode() if isinstance(key, bytes) else key

    @staticmethod
    def _bval(val: Any) -> bytes:
        return val if isinstance(val, bytes) else str(val).encode()

    async def hgetall(self, key: Any) -> dict[bytes, bytes]:
        return dict(self._store.get(self._skey(key), {}))

    async def hget(self, key: Any, field: Any) -> bytes | None:
        return self._store.get(self._skey(key), {}).get(self._bval(field))

    async def hset(self, key: Any, *args: Any, mapping: Any = None, **kwargs: Any) -> None:
        skey = self._skey(key)
        bucket = self._store.setdefault(skey, {})
        items = dict(mapping or {})
        if args:
            field, value = args
            items[field] = value
        items.update(kwargs)
        for field, value in items.items():
            bucket[self._bval(field)] = self._bval(value)

    async def hdel(self, key: Any, *fields: Any) -> int:
        bucket = self._store.get(self._skey(key))
        if not bucket:
            return 0
        removed = 0
        for field in fields:
            if bucket.pop(self._bval(field), None) is not None:
                removed += 1
        return removed

    async def exists(self, key: Any) -> int:
        skey = self._skey(key)
        return 1 if skey in self._store or skey in self._kv else 0

    async def delete(self, key: Any) -> None:
        self._store.pop(self._skey(key), None)
        self._kv.pop(self._skey(key), None)

    async def set(self, key: Any, value: Any, ex: Any = None, nx: bool = False) -> Any:
        skey = self._skey(key)
        if nx and skey in self._kv:
            return None
        self._kv[skey] = value
        return True

    def scan_iter(self, match: Any = None) -> Any:
        pattern = match.decode() if isinstance(match, bytes) else match

        async def _gen() -> Any:
            for k in [*self._store, *self._kv]:
                if pattern is None or fnmatch.fnmatch(k, pattern):
                    yield k.encode()

        return _gen()

    @asynccontextmanager
    async def lock(self, *args: Any, **kwargs: Any) -> AsyncIterator[None]:
        yield

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> Any:
        self.enqueued.append(args)
        self.enqueued_opts.append(kwargs)
        job_id = kwargs.get("_job_id") or next(self._job_ids)
        # arq writes the job's definition with its queue entry; a queued job runs only while it exists.
        self._kv[job_key_prefix + job_id] = "definition"
        return type("_Job", (), {"job_id": job_id})()


class DeleteOnLockRedis:
    """A :class:`FakeRedis` wrapper whose ``lock`` deletes one key on entry.

    Models a concurrent delete winning the per-schedule lock just before a
    locked schedule mutation (a ``safe_schedule_transition``, a paused-flag
    write, a delete) re-checks the hash under the lock.
    """

    def __init__(self, base: Any, key: str) -> None:
        self._base = base
        self._key = key

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    @asynccontextmanager
    async def lock(self, *args: Any, **kwargs: Any) -> AsyncIterator[None]:
        await self._base.delete(self._key)
        async with self._base.lock(*args, **kwargs):
            yield


class FakePubSub:
    """One pub/sub subscriber over a :class:`FakePubSubRedis` hub."""

    def __init__(self, hub: FakePubSubRedis) -> None:
        self._hub = hub
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._channels: set[str] = set()

    async def subscribe(self, channel: str) -> None:
        self._hub.subscribers.setdefault(channel, set()).add(self)
        self._channels.add(channel)
        # Mirror Redis's subscribe confirmation, sent before any published message.
        self._queue.put_nowait({"type": "subscribe", "channel": channel, "data": len(self._channels)})

    async def unsubscribe(self, channel: str) -> None:
        self._hub.subscribers.get(channel, set()).discard(self)
        self._channels.discard(channel)

    async def aclose(self) -> None:
        for channel in list(self._channels):
            await self.unsubscribe(channel)

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float | None = None) -> Any:
        _subscribe_types = ("subscribe", "unsubscribe", "psubscribe", "punsubscribe")
        try:
            while True:
                msg = await asyncio.wait_for(self._queue.get(), timeout)
                if ignore_subscribe_messages and msg.get("type") in _subscribe_types:
                    continue
                return msg
        except TimeoutError:
            return None

    def deliver(self, message: dict[str, Any]) -> None:
        self._queue.put_nowait(message)


class FakePubSubRedis(FakeRedis):
    """A :class:`FakeRedis` with a working in-process pub/sub hub."""

    def __init__(self) -> None:
        super().__init__()
        self.subscribers: dict[str, set[FakePubSub]] = {}

    def pubsub(self) -> FakePubSub:
        return FakePubSub(self)

    async def publish(self, channel: str, data: str) -> int:
        receivers = list(self.subscribers.get(channel, ()))
        for pubsub in receivers:
            pubsub.deliver({"type": "message", "channel": channel, "data": data})
        return len(receivers)


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def hub() -> FakePubSubRedis:
    return FakePubSubRedis()


def lease_of(fake: Any) -> Callable[[], Any]:
    """A stand-in for ``pool.arq_connection`` whose lease yields ``fake``."""

    @asynccontextmanager
    async def _lease() -> AsyncIterator[Any]:
        yield fake

    return _lease


@pytest.fixture
def bind_pool(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], None]:
    """Route the arq enqueue connection lease (``pool.arq_connection``) to a fake."""
    from tai42_backend_arq import pool

    def bind(fake: Any) -> None:
        monkeypatch.setattr(pool, "arq_connection", lease_of(fake))

    return bind


@pytest.fixture
def redis_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Serve an in-process fake Redis over TCP and point the backend's settings at it."""
    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    url = f"redis://{host}:{port}/0"
    monkeypatch.setenv("ARQ_REDIS_URL", url)
    reset_all_settings()
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        reset_all_settings()


def handle_of(job_factory: Callable[..., Any]) -> Callable[..., Any]:
    """A stand-in for a module's ``job_handle`` building each handle with ``job_factory(job_id, redis)``."""

    async def _handle(redis: Any, job_id: str, queue: str | None = None) -> Any:
        return job_factory(job_id, redis)

    return _handle


#: The settings queue (``ARQ_QUEUE_NAME``) the :func:`arq_redis` fixture runs under.
SETTINGS_QUEUE = "ns-1:arq:queue"


@contextmanager
def stack_named(queue_name: str) -> Iterator[None]:
    """Run the block as a process of the stack whose ``ARQ_QUEUE_NAME`` is ``queue_name``."""
    from tai42_kit.settings import reset_all_settings

    try:
        with pytest.MonkeyPatch.context() as env:
            env.setenv("ARQ_QUEUE_NAME", queue_name)
            reset_all_settings()
            yield
    finally:
        reset_all_settings()


@pytest.fixture
def settings_queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Set ``ARQ_QUEUE_NAME`` to :data:`SETTINGS_QUEUE` for every module reading the settings."""
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("ARQ_QUEUE_NAME", SETTINGS_QUEUE)
    reset_all_settings()
    try:
        yield SETTINGS_QUEUE
    finally:
        reset_all_settings()


@pytest.fixture
def arq_redis(settings_queue: str, bind_pool: Callable[[Any], None]) -> Any:
    """An ``ArqRedis`` over an in-memory fakeredis server on :func:`settings_queue`, bound as the enqueue lease."""
    import fakeredis
    from arq.connections import ArqRedis
    from redis.asyncio import ConnectionPool

    from tai42_backend_arq.settings import job_deserializer, job_serializer

    pool = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer()).connection_pool
    assert isinstance(pool, ConnectionPool)
    redis = ArqRedis(
        pool_or_conn=pool,
        job_serializer=job_serializer,
        job_deserializer=job_deserializer,
        default_queue_name=settings_queue,
    )
    bind_pool(redis)
    return redis


async def submit_job(**options: Any) -> Any:
    """Queue a ``tool_execution`` job for tool ``t`` through the task door with the given task options."""
    from tai42_backend_arq.task_door import ArqTaskDoor

    return await ArqTaskDoor().submit((), {"backend_tool_name": "t"}, options, None)


@pytest.fixture
async def queue(redis_url: str, settings_queue: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """An enqueue handle on the fake Redis server the worker consumes, on the settings queue."""
    import arq.worker
    from arq.connections import RedisSettings, create_pool

    from tai42_backend_arq.settings import job_deserializer, job_serializer

    async def no_redis_info(*_args: Any) -> None:
        return None

    # A worker's start logs the server's ``INFO``, a command the fake server does not serve.
    monkeypatch.setattr(arq.worker, "log_redis_info", no_redis_info)
    redis = await create_pool(
        RedisSettings.from_dsn(redis_url),
        job_serializer=job_serializer,
        job_deserializer=job_deserializer,
        default_queue_name=settings_queue,
    )
    try:
        yield redis
    finally:
        await redis.aclose()


@asynccontextmanager
async def built_worker(*options: str) -> AsyncIterator[Any]:
    """A built worker runtime for the block, standing for a worker process of its own, closed on exit.

    The fork guard a build installs is process-wide and takes one worker's tick, so it is dropped
    when the block ends, as that worker's process would end, and the next worker installs its own.
    """
    from tai42_backend_arq.worker import ArqWorkerRuntime

    with fork_gate.without_fork_guard():
        runtime = ArqWorkerRuntime.from_args(list(options))
        runtime.bind_progress(lambda *, next_within: None)
        await runtime.build()
        try:
            yield runtime
        finally:
            await runtime.aclose()


@asynccontextmanager
async def unlocked_schedule(redis: Any, schedule_name: str) -> AsyncIterator[None]:
    """A stand-in for ``schedule_lock``, whose release is a Lua script the TCP fake server does not run."""
    yield


class FakeJob:
    """Stand-in for ``arq.jobs.Job`` driven by canned statuses and a canned result.

    ``status()`` consumes one of ``statuses`` per call, the last repeating once the rest are used; a status
    or a result that is an exception is raised instead of returned.
    """

    def __init__(self, *, statuses: list[Any], result: Any) -> None:
        self._statuses = list(statuses)
        self._result = result

    async def status(self) -> Any:
        value = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        if isinstance(value, Exception):
            raise value
        return value

    async def result(self, timeout: float | None = None) -> Any:
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


class HangingJob:
    """Stand-in for ``arq.jobs.Job`` whose ``result`` never returns.

    ``entered`` is set once a ``result`` wait has begun, so a test can cancel the waiter mid-wait;
    ``status()`` answers ``status``.
    """

    def __init__(self, status: Any = None) -> None:
        self.entered = asyncio.Event()
        self._status = status

    async def status(self) -> Any:
        return self._status

    async def result(self, timeout: float | None = None) -> Any:
        self.entered.set()
        await asyncio.Event().wait()
