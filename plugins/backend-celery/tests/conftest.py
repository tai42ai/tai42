"""Bind a recording stub app before the plugin packages are imported.

The plugin registers everything through the global ``tai42_app`` handle at import
time (tools, extensions, the backend class), so a stub app is bound here — at
collection time, before any test module import — and records what was
registered for the suite to assert on. Individual fixtures then point the
relevant facets (clients, admin, monitoring, storage) at per-test fakes.
"""

from __future__ import annotations

import asyncio
import importlib
import threading
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import pytest
from celery.backends.cache import CacheBackend
from pydantic import TypeAdapter
from tai42_contract.app import tai42_app
from tai42_contract.secrets import SecretText
from tai42_kit.backend import private_loop
from tai42_kit.backend.fork_safety_testing import unshared_compute_pool
from tai42_kit.backend.testing import (
    RecordingFireInteractions,
    RecordingWorkerTools,
    StoredTemplates,
    WorkerLifecycle,
    host_loop_on_thread,
)
from tai42_kit.clients.testing import ClientsYieldingOne
from tai42_kit.compute import stop_compute_pool
from tai42_kit.fork_gate import fork_gate
from tai42_kit.liveness.testing import liveness_file_at
from tai42_kit.ownership.testing import AccessOffOwnership
from tai42_kit.plugins.testing import RecordingBackends, RecordingExtensions

# The plugin registers at its import, so each fixture imports what it runs of the plugin after the bind below.
if TYPE_CHECKING:
    from tai42_backend_celery.core.schedule_store import CeleryScheduleStore

    from ._beat_clock import Beat


class _StubAdmin:
    """Records admin primitive calls and returns configured results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.results: dict[str, Any] = {}
        self.live_manifest: dict[str, Any] = {"backend_module": "tai42_backend_celery"}

    def _record(self, op: str, *args: Any) -> Any:
        self.calls.append((op, args))
        result = self.results.get(op)
        if isinstance(result, Exception):
            raise result
        return result

    def update(self, manifest: Any) -> Any:
        return self._record("update", manifest)

    async def reload_mcp(self, title: str) -> Any:
        return self._record("reload_mcp", title)

    async def deregister_mcp(self, title: str) -> Any:
        return self._record("deregister_mcp", title)

    async def reload_config(self) -> Any:
        return self._record("reload_config")

    async def run_tool_reload(self, kind: str, action: str, name: str) -> Any:
        return self._record("run_tool_reload", kind, action, name)

    async def reload_failed_mcps(self) -> Any:
        return self._record("reload_failed_mcps")

    def list_failed_mcps(self) -> Any:
        return self._record("list_failed_mcps")


class _WorkerTools(RecordingWorkerTools):
    """The recording facet, over the tools a test puts in ``held`` by name, each with its input schema."""

    def __init__(self) -> None:
        super().__init__()
        self.held: dict[str, SimpleNamespace] = {}

    async def has_tool(self, key: str) -> bool:
        return key in self.held

    async def get_tool(self, key: str) -> SimpleNamespace:
        return self.held[key]


class _StubApp:
    def __init__(self) -> None:
        self.ownership = AccessOffOwnership()
        self.tools = _WorkerTools()
        self.extensions = RecordingExtensions()
        self.backends = RecordingBackends()
        self.clients = ClientsYieldingOne()
        self.admin = _StubAdmin()
        self.lifecycle = WorkerLifecycle()
        self.interactions = RecordingFireInteractions()
        self.storage = MagicMock()
        self.storage.resource_manager = StoredTemplates()
        self.monitoring = MagicMock()
        self.config = MagicMock()


class ReleaseRecorder:
    """Stand-in for celery's result backend: records the result objects released on it, and on which thread."""

    def __init__(self) -> None:
        self.released: list[tuple[str, int]] = []

    def remove_pending_result(self, result: Any) -> None:
        self.released.append((result.id, threading.get_ident()))


class _LoopReleases:
    """Stands in for the kit's loop-end release in the task loops: counts each release and notes the loop it ran on."""

    def __init__(self) -> None:
        self.calls = 0
        self.loops: list[asyncio.AbstractEventLoop] = []

    async def release(self) -> None:
        self.calls += 1
        self.loops.append(asyncio.get_running_loop())


stub_app_instance = _StubApp()
tai42_app.bind(stub_app_instance)
loop_release_recorder = _LoopReleases()

# Import the plugin ONCE, after the stub is bound, so the import-time
# registration side effects are recorded exactly as a host boot would fire
# them. The single top-package import is the whole discovery surface: it must
# register the backend, the Celery app + tasks, the tools, and the extensions.
importlib.import_module("tai42_backend_celery")

# A closed job loop's kit release is recorded rather than run, for the whole session, so a test can
# count the releases and see which loop each ran on (``loop_releases``).
pytest.MonkeyPatch().setattr(private_loop, "release_loop_bound_resources", loop_release_recorder.release)


@pytest.fixture
def stub_app() -> _StubApp:
    return stub_app_instance


@pytest.fixture
def beat(stub_app: _StubApp, monkeypatch: pytest.MonkeyPatch) -> Beat:
    """The beat on a clock the test moves, sharing its Redis stand-in with ``store``."""
    from ._beat_clock import beat_on_one_store

    return beat_on_one_store(stub_app, monkeypatch)


@pytest.fixture
def store() -> CeleryScheduleStore:
    from tai42_backend_celery.core.schedule_store import CeleryScheduleStore

    return CeleryScheduleStore()


@pytest.fixture
def live_broker() -> str:
    """The live Redis broker's URL, pinged."""
    from ._live_redis_worker import live_broker_url

    return live_broker_url()


@pytest.fixture
def run_worker() -> Iterator[Callable[..., Any]]:
    """Starts a worker for an app in a background thread; each is stopped at teardown."""
    from ._live_redis_worker import worker_threads

    with worker_threads() as start:
        yield start


def keep_secret(n: str, value: SecretText) -> None:
    """A tool whose ``value`` is a secret."""


@pytest.fixture
def secret_tool(stub_app: _StubApp) -> str:
    """The name of a tool the app holds, whose argument ``value`` is a secret and ``n`` is none."""
    stub_app.tools.held[keep_secret.__name__] = SimpleNamespace(
        parameters=TypeAdapter(cast("Any", keep_secret)).json_schema()
    )
    return keep_secret.__name__


def echo(n: str, x: int = 0) -> None:
    """A tool none of whose arguments is a secret."""


@pytest.fixture
def plain_tool(stub_app: _StubApp) -> str:
    """The name of a tool the app holds, none of whose arguments is a secret."""
    stub_app.tools.held[echo.__name__] = SimpleNamespace(parameters=TypeAdapter(cast("Any", echo)).json_schema())
    return echo.__name__


@pytest.fixture
def loop_releases() -> _LoopReleases:
    return loop_release_recorder


@pytest.fixture(autouse=True)
def liveness_path(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Point the liveness file at a per-test path, so no test reads or writes the default one."""
    with liveness_file_at(tmp_path_factory.mktemp("liveness") / "liveness") as path:
        yield path


@pytest.fixture(autouse=True)
def _fresh_progress_registrations(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No process state on the app, no fork guard installed, and the app's consumer and worker steps,
    the worker's signal receivers and celery's current app restored.

    A launch's build sets its process's state on the app it runs (the reporters, the embedded beat,
    the job watch, the host loop) and connects celery's process-wide signal receivers, as one
    process runs one runtime; each test stands for its own process. The fork gate's guard a worker
    build installs is process-wide too, so it is undone as well, and so is the current app a test's
    own app takes over, which a task made with no app reads its process state from.
    """
    from celery import _state as celery_state
    from celery import signals

    from tai42_backend_celery.core import embedded_beat, liveness_step
    from tai42_backend_celery.core.app import celery_app

    for state in ("beat_reporter", "worker_progress", "embedded_beat", "job_watch", "shared_loop"):
        monkeypatch.setattr(celery_app, state, None)
    blueprints = [liveness_step.consumer_steps(celery_app), embedded_beat.worker_steps(celery_app)]
    before = [set(steps) for steps in blueprints]
    connected = [
        signals.beat_init,
        signals.celeryd_after_setup,
        signals.worker_ready,
        signals.worker_process_init,
        signals.worker_process_shutdown,
        signals.worker_shutdown,
        signals.setup_logging,
    ]
    # A Signal instance always holds a receivers list; only the class attribute is None.
    receivers = [list(signal.receivers or []) for signal in connected]
    current_app = celery_state.get_current_app()
    assert current_app is not None
    with fork_gate.without_fork_guard():
        yield
    current_app.set_current()
    for signal, kept in zip(connected, receivers, strict=True):
        signal.receivers = kept
        signal.sender_receivers_cache.clear()
    for steps, kept in zip(blueprints, before, strict=True):
        steps.clear()
        steps.update(kept)


@pytest.fixture(autouse=True)
def _unshared_compute_pool() -> Iterator[None]:
    """Keep the fork guard a test installs from sharing the test session's compute pool.

    Sharing starts a serving thread for the life of the process and points every later fork at this
    process's pool; each test stands for its own process, so one that shares does so in a process
    it forks.
    """
    with unshared_compute_pool():
        yield


@pytest.fixture
def result_backend(monkeypatch: pytest.MonkeyPatch) -> CacheBackend:
    """An empty in-memory result backend for the plugin's tasks, read by a task run in the test process."""
    from celery.backends import cache
    from kombu.utils.functional import LRUCache

    from tai42_backend_celery.core.app import celery_app
    from tai42_backend_celery.core.tasks import AsyncTask

    # Celery's in-memory store is one for the process.
    monkeypatch.setattr(cache, "_DUMMY_CLIENT_CACHE", LRUCache())
    backend = CacheBackend(app=celery_app, url="memory://")
    monkeypatch.setattr(AsyncTask, "backend", backend)
    return backend


@pytest.fixture
def stored_results(result_backend: CacheBackend, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A tool's task run in this process stores its end as a worker does, and every reader reads it there."""
    from celery.result import AsyncResult

    from tai42_backend_celery.core import inspection, task_door
    from tai42_backend_celery.core.tasks import tool_execution

    monkeypatch.setattr(tool_execution, "store_eager_result", True)
    for reader in (task_door, inspection):
        monkeypatch.setattr(
            reader, "AsyncResult", lambda task_id, app=None: AsyncResult(task_id, app=app, backend=result_backend)
        )
    yield
    tool_execution.close_loop()


@pytest.fixture
def failed_run_task(stored_results: None) -> str:
    """The id of a finished task whose tool's run failed with an outcome and a reply, stored as a worker stores it."""
    from tai42_contract.interactions import RunTerminalFailed

    from tai42_backend_celery.core.tasks import tool_execution

    stub_app_instance.tools.run_error = RunTerminalFailed(
        {"status": "error", "code": 7}, reply="Try again tomorrow.", run_delivery_id="run-1"
    )
    try:
        tool_execution.apply(kwargs={"backend_tool_name": "probe"}, task_id="failed-run")
    finally:
        stub_app_instance.tools.run_error = None
    return "failed-run"


@pytest.fixture
def host_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """A loop the host runs on a thread of its own, as it runs its loop on a green pool's main green thread."""
    with host_loop_on_thread() as loop:
        yield loop


@pytest.fixture(autouse=True)
def _no_compute_pool_left_running() -> Iterator[None]:
    """The process compute pool a test's jq evaluation started is stopped when the test ends.

    The pool is process-wide state (worker processes plus its manager threads); each test stands for
    its own process, so the next test starts with none running.
    """
    yield
    stop_compute_pool()


@pytest.fixture(autouse=True)
def _reset_stub_state() -> Any:
    """Per-test isolation for the mutable parts of the process-wide stub."""
    stub_app_instance.tools.held.clear()
    stub_app_instance.tools.run_calls.clear()
    stub_app_instance.tools.run_result = None
    stub_app_instance.tools.detached_seen.clear()
    stub_app_instance.tools.bounded_seen.clear()
    stub_app_instance.tools.offloads.clear()
    stub_app_instance.interactions.visit_calls.clear()
    stub_app_instance.interactions.binds.clear()
    stub_app_instance.interactions.parked_contexts.clear()
    stub_app_instance.interactions.fire_identity = None
    stub_app_instance.interactions.park_sentinel = None
    stub_app_instance.storage.resource_manager.templates.clear()
    stub_app_instance.clients.client = None
    loop_release_recorder.calls = 0
    loop_release_recorder.loops.clear()
    stub_app_instance.admin.calls.clear()
    stub_app_instance.admin.results.clear()
    stub_app_instance.admin.live_manifest = {"backend_module": "tai42_backend_celery"}
    # Fresh Event per test: an asyncio.Event binds to the loop of its first await
    # (``_LoopBoundMixin``), and each async test runs on its own loop, so a reused
    # Event would raise "bound to a different event loop".
    stub_app_instance.lifecycle.ready = asyncio.Event()
    stub_app_instance.lifecycle.ready.set()
    stub_app_instance.monitoring.reset_mock(side_effect=True)
    stub_app_instance.config.reset_mock()
    return None


class FakePipeline:
    """Buffered-command pipeline over a :class:`FakeRedis` (MULTI/EXEC shape).

    Commands queue synchronously (each call returns the pipeline) and
    ``execute`` runs them as one uninterruptible batch against the base
    ``FakeRedis`` state operations — like a real transaction, a subclass's
    command overrides (the tests' concurrent writers) cannot interleave inside
    it. A concurrent write is modeled at the batch boundary via
    :meth:`FakeRedis.on_pipeline_execute`.
    """

    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._commands: list[tuple[str, tuple[Any, ...]]] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        self._commands = []
        return False

    def hget(self, key: str, field: str) -> FakePipeline:
        self._commands.append(("hget", (key, field)))
        return self

    async def hmget(self, key: str, *fields: str) -> list[Any]:
        """Answered at once, as a watching pipeline answers its reads."""
        return [await self._redis.hget(key, field) for field in fields]

    def multi(self) -> None:
        """Start the transaction: every command after it is buffered, as each of this pipeline's is."""

    def hdel(self, key: str, field: str) -> FakePipeline:
        self._commands.append(("hdel", (key, field)))
        return self

    def zscore(self, zset: str, member: str) -> FakePipeline:
        self._commands.append(("zscore", (zset, member)))
        return self

    def srem(self, key: str, member: str) -> FakePipeline:
        self._commands.append(("srem", (key, member)))
        return self

    def sismember(self, key: str, member: str) -> FakePipeline:
        self._commands.append(("sismember", (key, member)))
        return self

    def hexists(self, key: str, field: str) -> FakePipeline:
        self._commands.append(("hexists", (key, field)))
        return self

    def zrem(self, zset: str, member: str) -> FakePipeline:
        self._commands.append(("zrem", (zset, member)))
        return self

    def delete(self, key: str) -> FakePipeline:
        self._commands.append(("delete", (key,)))
        return self

    def hset(self, key: str, field: str, value: Any) -> FakePipeline:
        self._commands.append(("hset", (key, field, value)))
        return self

    def zadd(self, zset: str, mapping: dict[str, float]) -> FakePipeline:
        self._commands.append(("zadd", (zset, mapping)))
        return self

    async def execute(self) -> list[Any]:
        commands, self._commands = self._commands, []
        self._redis.on_pipeline_execute(commands)
        return [await getattr(FakeRedis, name)(self._redis, *args) for name, args in commands]


class FakeRedis:
    """Minimal async redis stub backed by an in-memory hash-of-hashes + zset."""

    def __init__(self, hashes: dict[str, dict[str, Any]] | None = None, zset: dict[str, float] | None = None) -> None:
        self.hashes = hashes or {}
        self.zset = zset or {}

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)

    async def transaction(
        self, func: Callable[[FakePipeline], Awaitable[Any]], *watches: str, value_from_callable: bool = False
    ) -> Any:
        """One attempt: no other writer's change is watched for."""
        pipe = self.pipeline()
        value = await func(pipe)
        replies = await pipe.execute()
        return value if value_from_callable else replies

    def on_pipeline_execute(self, commands: list[tuple[str, tuple[Any, ...]]]) -> None:
        """Hook for tests: a concurrent write landing just before a pipeline
        batch executes (the batch itself is atomic)."""

    async def hget(self, key: str, field: str) -> Any:
        return self.hashes.get(key, {}).get(field)

    async def hset(self, key: str, field: str, value: Any) -> None:
        self.hashes.setdefault(key, {})[field] = value

    async def hexists(self, key: str, field: str) -> bool:
        return field in self.hashes.get(key, {})

    async def hdel(self, key: str, field: str) -> int:
        return 1 if self.hashes.get(key, {}).pop(field, None) is not None else 0

    async def zscore(self, _zset: str, member: str) -> Any:
        return self.zset.get(member)

    async def srem(self, _key: str, _member: str) -> int:
        return 0

    async def sismember(self, _key: str, _member: str) -> int:
        return 0

    async def zadd(self, _zset: str, mapping: dict[str, float]) -> int:
        self.zset.update(mapping)
        return len(mapping)

    async def zrem(self, _zset: str, member: str) -> int:
        return 1 if self.zset.pop(member, None) is not None else 0

    async def zrange(self, _zset: str, start: int, end: int, withscores: bool = False) -> list[Any]:
        members = [m.encode() if isinstance(m, str) else m for m in self.zset]
        if withscores:
            return [(m, self.zset[m.decode() if isinstance(m, bytes) else m]) for m in members]
        return members

    async def exists(self, key: str) -> int:
        return 1 if key in self.hashes else 0

    async def delete(self, key: str) -> int:
        return 1 if self.hashes.pop(key, None) is not None else 0


@pytest.fixture
def fake_redis(stub_app: _StubApp) -> FakeRedis:
    redis = FakeRedis()
    stub_app.clients.client = redis
    return redis
