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
import itertools
import threading
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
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
from tai42_contract.extensions import ExtensionKind
from tai42_contract.interactions import VisitOutcome
from tai42_contract.ownership import (
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    RecordDisabledError,
)
from tai42_contract.states import StateContext
from tai42_contract.template import TemplatedText, TemplateNotFoundError
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import run_bound
from tai42_kit.utils.state_context import current_state_context, state_context

# -- The recording stub app ------------------------------------------------------


#: The ownership fields every schedule a test stores carries: the one principal's, access control off.
SCHEDULE_OWNERSHIP = ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None)
SCHEDULE_OWNERSHIP_JSON = SCHEDULE_OWNERSHIP.model_dump_json()

#: The ownership fields a listed schedule row carries for :data:`SCHEDULE_OWNERSHIP`.
SCHEDULE_OWNERSHIP_ROW = {**SCHEDULE_OWNERSHIP.model_dump(mode="json"), "transferred_by": None, "transferred_at": None}


class StubTools:
    def __init__(self) -> None:
        self.registered: dict[str, Callable[..., Any]] = {}
        self.tags: dict[str, set[str]] = {}
        self.run_tool_mock = AsyncMock(return_value=None)
        # The detached flag observed inside each call — a worker execution has no
        # live caller, so the tool must run detached and the turn budget be skipped.
        self.detached_seen: list[bool] = []
        # The bounded flag observed inside each call — a worker execution runs under its job budget.
        self.bounded_seen: list[bool] = []
        # The ``offload_sync`` value each call received — a worker execution runs a
        # blocking sync tool off the shared event loop.
        self.offloads: list[bool] = []

    def tool(self, *args: Any, force: bool = False, **kwargs: Any) -> Any:
        tags = kwargs.get("tags", set())

        def register(func: Callable[..., Any]) -> Callable[..., Any]:
            self.registered[func.__name__] = func
            self.tags[func.__name__] = tags
            return func

        if args and callable(args[0]):
            return register(args[0])
        return register

    async def run_tool(
        self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, extras: dict[str, Any] | None = None
    ) -> Any:
        self.detached_seen.append(in_detached_run())
        self.bounded_seen.append(run_bound() is not None)
        self.offloads.append(offload_sync)
        return await self.run_tool_mock(key, arguments)


class StubExtensions:
    def __init__(self) -> None:
        self.registered: dict[str, tuple[ExtensionKind, Callable[..., Any]]] = {}

    def extension(self, f: Callable[..., Any] | None = None, *, kind: ExtensionKind, name: str | None = None) -> Any:
        def register(func: Callable[..., Any]) -> Callable[..., Any]:
            self.registered[name or func.__name__] = (kind, func)
            return func

        if f and callable(f):
            return register(f)
        return register


class StubBackends:
    def __init__(self) -> None:
        self.registered_cls: type | None = None
        self.instance: Any = None

    def register_backend(self, cls: type | None = None) -> Any:
        def decorator(klass: type) -> type:
            self.registered_cls = klass
            self.instance = klass()
            return klass

        return decorator(cls) if cls is not None else decorator


class StubLifecycle:
    """Records shutdown handlers and drives the boot-ready latch the worker gate
    awaits. ``ready`` is pre-set, so ``wait_until_ready`` resolves at once unless a
    test clears it to exercise the gate. ``waiting_on_fleet`` is set inside a
    ``waiting_on_fleet_work`` span and ``fleet_waits`` counts the spans. ``admitted_job``
    admits nothing: no serving generation counts the stub's jobs."""

    def __init__(self) -> None:
        self.shutdown_handlers: list[Callable[..., Any]] = []
        self.ready = asyncio.Event()
        self.ready.set()
        self.fleet_waits = 0
        self.waiting_on_fleet = False

    def on_shutdown(self, func: Callable[..., Any]) -> Callable[..., Any]:
        self.shutdown_handlers.append(func)
        return func

    async def wait_until_ready(self) -> None:
        await self.ready.wait()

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


class StubInteractions:
    """Records each job's bind ``backend_fire`` enters, its door's, and the ``visit`` it drives.

    The continuation frame deposits the job's carried context under the ``continuation`` door.
    ``visit`` runs the start callable (so the tool runs under the deposited context) and reports a
    result; with ``park_sentinel`` set it reports a caller-ask park instead, so a follow-up
    whose tool asks hands back the re-park sentinel rather than a value.
    """

    def __init__(self) -> None:
        self.visit_calls: list[SimpleNamespace] = []
        self.binds: list[tuple[str, str | None, str | None]] = []
        self.fire_owners: list[str] = []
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

    def bound_execution_identity_for_fire(self, runs_as: str | None, fingerprint: str | None, *, owner: str) -> Any:
        self.binds.append(("schedule", runs_as, fingerprint))
        self.fire_owners.append(owner)

        @asynccontextmanager
        async def _cm() -> AsyncIterator[None]:
            yield

        return _cm()

    @asynccontextmanager
    async def continuation_job_frame(
        self, runs_as: str | None, fingerprint: str | None, context: StateContext | None
    ) -> AsyncIterator[None]:
        self.binds.append(("continuation", runs_as, fingerprint))
        if context is None:
            yield
            return
        with state_context(context.model_copy(update={"door": "continuation"})):
            yield


class StubWriter:
    """The monitoring writer: counts the shutdowns a forked child's eviction makes."""

    def __init__(self) -> None:
        self.shutdown_calls = 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class StubMonitoringBackend:
    def __init__(self) -> None:
        self.writer = StubWriter()


class StubMonitoring:
    def __init__(self) -> None:
        self.active = StubMonitoringBackend()


class StubOwnership:
    """The ownership facet as access control off has it: the one principal owns every record.

    A use of a disabled record is refused; every check asked is recorded in :attr:`checks`.
    """

    def __init__(self) -> None:
        self.registered: list[OwnedKindRegistration] = []
        self.checks: list[tuple[OwnershipAct, str]] = []

    def register(self, registration: OwnedKindRegistration) -> None:
        self.registered.append(registration)

    async def check(self, record: OwnedRecord, act: OwnershipAct, *, name: str, feature: str) -> None:
        self.checks.append((act, name))
        if act is OwnershipAct.USE and not record.enabled:
            raise RecordDisabledError(record.ownership_kind, name)

    async def in_reach[K, R: OwnedRecord](self, keyed: Iterable[tuple[K, R]], *, feature: str) -> list[tuple[K, R]]:
        return list(keyed)

    @asynccontextmanager
    async def owned_write(self, kind: OwnedKind, owner: str | None) -> AsyncIterator[str | None]:
        yield owner


class StubApp:
    def __init__(self) -> None:
        self.ownership = StubOwnership()
        self.tools = StubTools()
        self.extensions = StubExtensions()
        self.backends = StubBackends()
        self.lifecycle = StubLifecycle()
        self.admin = StubAdmin()
        self.interactions = StubInteractions()
        self.storage = StubStorage()
        self.monitoring = StubMonitoring()


_stub_app = StubApp()
tai42_app.bind(_stub_app)

# Imported AFTER the bind so every import-time registration lands in the stub.
import tai42_backend_arq  # noqa: E402,F401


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
def stub_app() -> StubApp:
    return _stub_app


def backend_tools() -> SimpleNamespace:
    """The registered ``backend_*`` tools, each an attribute by its name."""
    return SimpleNamespace(**_stub_app.tools.registered)


@pytest.fixture(autouse=True)
def _unguarded_fork_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test with no fork guard installed, and drop the one a built worker installs when it ends.

    The guard is process-wide and each test stands for its own process, so a test's forks are
    guarded only by the guard that test installs.
    """
    from tai42_kit.fork_gate import fork_gate

    monkeypatch.setattr(fork_gate._fork_hooks, "guard", None)


@pytest.fixture(autouse=True)
def _reset_stub_run_tool() -> None:
    _stub_app.tools.run_tool_mock = AsyncMock(return_value=None)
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
    from tai42_backend_arq import settings as settings_module

    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    url = f"redis://{host}:{port}/0"
    monkeypatch.setenv("ARQ_REDIS_URL", url)
    settings_module.arq_settings.cache_clear()
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        settings_module.arq_settings.cache_clear()


def handle_of(job_factory: Callable[..., Any]) -> Callable[..., Any]:
    """A stand-in for a module's ``job_handle`` building each handle with ``job_factory(job_id, redis)``."""

    async def _handle(redis: Any, job_id: str, queue: str | None = None) -> Any:
        return job_factory(job_id, redis)

    return _handle


#: The settings queue (``ARQ_QUEUE_NAME``) the :func:`arq_redis` fixture runs under.
SETTINGS_QUEUE = "ns-1:arq:queue"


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
