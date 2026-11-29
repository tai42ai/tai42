"""Bind a recording stub app before the plugin packages are imported.

The plugin registers everything through the global ``tai42_app`` handle at import
time (tools, extensions, the backend class), so a stub app is bound here — at
collection time, before any test module import — and records what was
registered for the suite to assert on. Individual fixtures then point the
relevant facets (clients, admin, monitoring, storage) at per-test fakes.
"""

from __future__ import annotations

import asyncio
import fnmatch
import threading
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import ScheduleOwnership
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
from tai42_kit.compute import stop_compute_pool
from tai42_kit.utils.detached_util import in_detached_run
from tai42_kit.utils.run_bound import run_bound
from tai42_kit.utils.state_context import current_state_context, state_context

#: The ownership fields every schedule a test stores carries: the one principal's, access control off.
SCHEDULE_OWNERSHIP = ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None)
SCHEDULE_OWNERSHIP_JSON = SCHEDULE_OWNERSHIP.model_dump_json()

#: The ownership fields a listed schedule row carries for :data:`SCHEDULE_OWNERSHIP`.
SCHEDULE_OWNERSHIP_ROW = {**SCHEDULE_OWNERSHIP.model_dump(mode="json"), "transferred_by": None, "transferred_at": None}


class _RecordingTools:
    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}
        self.tags: dict[str, set[str]] = {}
        self.run_tool_calls: list[tuple[str, dict[str, Any]]] = []
        self.run_tool_result: Any = None
        # The detached flag observed inside each call — a worker execution has no
        # live caller, so the tool must run detached and the turn budget be skipped.
        self.detached_seen: list[bool] = []
        # The bounded flag observed inside each call — a worker execution runs under its job budget.
        self.bounded_seen: list[bool] = []
        # The ``offload_sync`` value each call received — a worker execution runs a
        # blocking sync tool off the shared event loop.
        self.offloads: list[bool] = []

    def tool(self, func: Any = None, /, *args: Any, **kwargs: Any) -> Any:
        tags = kwargs.get("tags", set())
        if callable(func):
            self.registered[func.__name__] = func
            self.tags[func.__name__] = tags
            return func

        def decorate(f: Any) -> Any:
            self.registered[f.__name__] = f
            self.tags[f.__name__] = tags
            return f

        return decorate

    async def run_tool(
        self, key: str, arguments: dict[str, Any], *, offload_sync: bool = False, extras: dict[str, Any] | None = None
    ) -> Any:
        self.run_tool_calls.append((key, arguments))
        self.detached_seen.append(in_detached_run())
        self.bounded_seen.append(run_bound() is not None)
        self.offloads.append(offload_sync)
        return self.run_tool_result


class _RecordingExtensions:
    def __init__(self) -> None:
        self.registered: dict[str, tuple[Any, Any]] = {}

    def extension(self, f: Any = None, *, kind: Any = None, name: str | None = None) -> Any:
        def decorate(fn: Any) -> Any:
            self.registered[name or fn.__name__] = (kind, fn)
            return fn

        return decorate(f) if callable(f) else decorate


class _RecordingBackends:
    def __init__(self) -> None:
        self.registered_cls: type | None = None
        self.instance: Any = None

    def register_backend(self, cls: type | None = None) -> Any:
        def decorate(klass: type) -> type:
            self.registered_cls = klass
            self.instance = klass()
            return klass

        return decorate(cls) if cls is not None else decorate


class _ClientCtx:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def __aenter__(self) -> Any:
        return self._client

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _StubClients:
    def __init__(self) -> None:
        self.client: Any = None

    def client_ctx(self, client_cls: Any, settings: Any = None, **kwargs: Any) -> _ClientCtx:
        if self.client is None:
            raise RuntimeError("test must set stub_app.clients.client before using a redis-backed tool")
        return _ClientCtx(self.client)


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


class _StubResourceManager:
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


class _RecordingLifecycle:
    """Records ``on_fleet_op_applied`` registrations and drives the boot-ready latch
    the worker gate awaits. ``ready`` is pre-set, so ``wait_until_ready`` resolves at
    once unless a test clears it to exercise the gate. ``waiting_on_fleet`` is set
    inside a ``waiting_on_fleet_work`` span and ``fleet_waits`` counts the spans.
    ``admitted_job`` admits nothing: no serving generation counts the stub's jobs."""

    def __init__(self) -> None:
        self.fleet_op_applied: list[Any] = []
        self.ready = asyncio.Event()
        self.ready.set()
        self.fleet_waits = 0
        self.waiting_on_fleet = False

    def on_fleet_op_applied(self, func: Any) -> Any:
        self.fleet_op_applied.append(func)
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


class _RecordingInteractions:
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


class _StubApp:
    def __init__(self) -> None:
        self.ownership = StubOwnership()
        self.tools = _RecordingTools()
        self.extensions = _RecordingExtensions()
        self.backends = _RecordingBackends()
        self.clients = _StubClients()
        self.admin = _StubAdmin()
        self.lifecycle = _RecordingLifecycle()
        self.interactions = _RecordingInteractions()
        self.storage = MagicMock()
        self.storage.resource_manager = _StubResourceManager()
        self.monitoring = MagicMock()
        self.config = MagicMock()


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
from tai42_kit.backend import private_loop as _private_loop  # noqa: E402

import tai42_backend_celery  # noqa: E402,F401

# A closed job loop's kit release is recorded rather than run, for the whole session, so a test can
# count the releases and see which loop each ran on (``loop_releases``).
pytest.MonkeyPatch().setattr(_private_loop, "release_loop_bound_resources", loop_release_recorder.release)

# The live modules' in-process worker fixture, shared by every module that drives one.
from ._live_redis_worker import run_worker  # noqa: E402,F401


@pytest.fixture
def stub_app() -> _StubApp:
    return stub_app_instance


@pytest.fixture
def loop_releases() -> _LoopReleases:
    return loop_release_recorder


@pytest.fixture(autouse=True)
def liveness_path(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Point the liveness file at a per-test path, so no test reads or writes the default one."""
    from tai42_kit.liveness import backend_liveness_settings

    path = tmp_path_factory.mktemp("liveness") / "liveness"
    monkeypatch.setenv("TAI_BACKEND_LIVENESS_PATH", str(path))
    backend_liveness_settings.cache_clear()
    yield path
    backend_liveness_settings.cache_clear()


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
    from tai42_kit.fork_gate import fork_gate

    from tai42_backend_celery.core import embedded_beat, liveness_step
    from tai42_backend_celery.core.app import celery_app

    monkeypatch.setattr(fork_gate._fork_hooks, "guard", None)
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
    yield
    current_app.set_current()
    for signal, kept in zip(connected, receivers, strict=True):
        signal.receivers = kept
        signal.sender_receivers_cache.clear()
    for steps, kept in zip(blueprints, before, strict=True):
        steps.clear()
        steps.update(kept)


@pytest.fixture(autouse=True)
def _unshared_compute_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the fork guard a test installs from sharing the test session's compute pool.

    Sharing starts a serving thread for the life of the process and points every later fork at this
    process's pool; each test stands for its own process, so one that shares does so in a process
    it forks.
    """
    from tai42_kit.backend import fork_safety

    monkeypatch.setattr(fork_safety, "share_compute_pool", lambda: None)


@pytest.fixture
def host_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """A loop the host runs on a thread of its own, as it runs its loop on a green pool's main green thread."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="host loop", daemon=True)
    thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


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
    stub_app_instance.tools.run_tool_calls.clear()
    stub_app_instance.tools.run_tool_result = None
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

    def zscore(self, zset: str, member: str) -> FakePipeline:
        self._commands.append(("zscore", (zset, member)))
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

    async def scan_iter(self, match: str | bytes | None = None) -> Any:
        """Yield entry-hash keys (as bytes, exercising the decode path) matching a
        glob, modelling the redbeat:* union walk. The schedule zset is a separate
        attribute here, not a scannable key, so only entry hashes are yielded."""
        pattern = match.decode() if isinstance(match, bytes | bytearray) else match
        for key in list(self.hashes):
            if pattern is None or fnmatch.fnmatch(key, pattern):
                yield key.encode()

    async def exists(self, key: str) -> int:
        return 1 if key in self.hashes else 0

    async def delete(self, key: str) -> int:
        return 1 if self.hashes.pop(key, None) is not None else 0


@pytest.fixture
def fake_redis(stub_app: _StubApp) -> FakeRedis:
    redis = FakeRedis()
    stub_app.clients.client = redis
    return redis
