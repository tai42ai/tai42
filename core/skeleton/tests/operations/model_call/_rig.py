"""The model call's test rig: a scripted model, one in-process store per checkpoint provider and the pause index on an
in-process Redis, bound alone under the platform's own app or with tools in reach under an app that serves them, a
principal and a run row."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fakeredis import aioredis
from langgraph.checkpoint.memory import InMemorySaver
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    RunDoor,
    RunEndRecord,
    SuspendedInteraction,
    get_resume_continuation_tool,
    reset_drive_redelivery,
    set_drive_redelivery,
)
from tai42_contract.ownership import RecordFrame
from tai42_contract.presets import PresetParkStages
from tai42_contract.states import StateContext, UnitCommitResult
from tai42_contract.tools import RetryLevel, get_run_delivery_id
from tai42_kit.interactions import park_drivers
from tai42_kit.interactions.park_index import ParkIndex
from tai42_kit.llm import call_model
from tai42_kit.llm.checkpoint.retention import ThreadRetention
from tai42_kit.time_testing import park_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.build import build_app
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring import NoOpMonitoring
from tai42_skeleton.operations.model_call import thread_lease, thread_store
from tai42_skeleton.operations.model_call.input import ModelCallArguments
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.operation import run_model_call
from tai42_skeleton.operations.model_call.pause import index as pause_index_module
from tai42_skeleton.operations.model_call.pause.driver import register_model_call_driver
from tai42_skeleton.settings.model_call import ModelCallRedisSettings
from tai42_skeleton.utils import redis_lease

from ..._fakes.memory_resource_manager import resource_manager_holding
from ..._fakes.scripted_chat import ScriptedChatModel

platform_app = build_app()

#: The durable provider the rig's pausing calls keep their threads on.
DURABLE = "redis"


@dataclass
class RigTool:
    """A tool of the rig: what the model call reads of a client tool, and the call it makes."""

    name: str
    run: Callable[..., Any]
    description: str = "A tool of the rig."
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    pauses: bool = False
    meta: dict[str, Any] | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def invoke(self, arguments: dict[str, Any]) -> Any:
        self.calls.append(dict(arguments))
        result = self.run(**arguments)
        return await result if inspect.isawaitable(result) else result


class HeldTool:
    """A tool ``slow`` that runs until released: each call sets ``running`` and waits for ``released``."""

    def __init__(self) -> None:
        self.running, self.released = asyncio.Event(), asyncio.Event()
        self.tool = RigTool(name="slow", run=self._run)

    async def _run(self) -> str:
        self.running.set()
        await park_until(self.released)
        return "slow done"


class RigTools:
    """The tools facet the model call reads: the registry, the client handles, the retry level each binding of them
    was asked for, and which tools pause."""

    def __init__(self) -> None:
        self.tools: dict[str, RigTool] = {}
        self.bound_at: list[RetryLevel | None] = []
        self.registered: dict[str, Callable[..., Any]] = {}

    def add(self, tool: RigTool) -> RigTool:
        self.tools[tool.name] = tool
        return tool

    async def get_tools(self) -> dict[str, Any]:
        return dict(self.tools)

    async def has_tool(self, name: str) -> bool:
        return name in self.tools

    async def get_client_tools(
        self, names: list[str] | None = None, *, retry: RetryLevel | None = None
    ) -> list[RigTool]:
        self.bound_at.append(retry)
        return [self.tools[name] for name in names or []]

    async def pauses(self, name: str) -> bool:
        return self.tools[name].pauses if name in self.tools else False

    def tool(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(func: Callable[..., Any]) -> Callable[..., Any]:
            self.registered[kwargs.get("name") or func.__name__] = func
            return func

        return register


class RigInteractions:
    """The interactions facet a pause and its resume read: every resume admitted, a chained end settled as it is, no
    identity bound, and no waiting run's door held."""

    async def assert_resume_authorized(self, interaction_id: str) -> None:
        return None

    async def settle_chained_terminal(self, chain_key: str, result: Any) -> Any:
        return result

    def capture_run_end_record(self) -> RunEndRecord:
        return RunEndRecord(run_delivery_id=get_run_delivery_id(), nested=False, stages=PresetParkStages())

    def run_end_record_bound(self, _record: RunEndRecord) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    async def settle_run_end(self, result: Any) -> Any:
        return result

    def redelivery_horizon_seconds(self) -> int:
        return 60

    def current_fire_identity(self) -> None:
        return None

    def run_record_frames(self) -> tuple[RecordFrame, ...]:
        return ()

    async def record_waiter(self, chain_key: str, door: RunDoor, *, until: datetime | None) -> None:
        return None

    async def keep_waiter(self, chain_key: str, *, until: datetime | None) -> None:
        return None

    async def forget_waiter(self, chain_key: str) -> None:
        return None


class RigStates:
    """The states facet a pause reads where no unit of work is open: there is nothing staged to save."""

    async def save_staged(self) -> UnitCommitResult:
        return UnitCommitResult()


class _LeaseRedis:
    """The rig's Redis as a lease's client: its in-process pubsub never reconnects, so it takes no hook for it."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis
        self.eval, self.get = redis.eval, redis.get

    def pubsub(self, *, on_reconnect: Callable[[], None]) -> Any:
        return self._redis.pubsub()


@dataclass
class RigStores:
    """The model call's stores of one test: one in-process saver per checkpoint provider, the pause Redis, the threads
    marked active and finished and kept longer, the retention each saver was opened and each mark was made with, the
    models the calls are built with, and the provider and the settings each was built from; each call runs under the
    app bound."""

    savers: dict[str, InMemorySaver] = field(default_factory=dict)
    redis: Any = field(default_factory=lambda: aioredis.FakeRedis(decode_responses=True))
    models: list[ScriptedChatModel] = field(default_factory=list)
    built_from: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    active: list[tuple[str, str]] = field(default_factory=list)
    finished: list[tuple[str, str]] = field(default_factory=list)
    kept: list[tuple[str, str, datetime]] = field(default_factory=list)
    opened_for: list[ThreadRetention | None] = field(default_factory=list)
    active_for: list[ThreadRetention | None] = field(default_factory=list)
    finished_for: list[ThreadRetention | None] = field(default_factory=list)

    def script(self, *steps: Any) -> ScriptedChatModel:
        """The model built after those scripted before it, answering ``steps`` in turn."""
        model = ScriptedChatModel(list(steps))
        self.models.append(model)
        return model

    async def call(self, *, principal: str = "alice", run: str = "run-1", **arguments: Any) -> Any:
        """Run one model call as ``principal`` under the run row ``run``."""
        identity = CallerIdentity(user_id=principal, principal=principal, key_fingerprint="")
        with (
            execution_identity_scope(identity),
            state_context(StateContext(door="api:model-call", candidates=None, thread=None, run=run)),
        ):
            return await run_model_call(ModelCallArguments.model_validate(arguments))

    def lines(self, thread: str = "t") -> list[tuple[str, str]]:
        """The messages ``alice``'s thread ``thread`` holds, each its type and text; none where it is not stored."""
        latest = self.savers[DURABLE].get_tuple({"configurable": {"thread_id": stored_thread_name("alice", thread)}})
        messages = latest.checkpoint["channel_values"].get("messages", []) if latest is not None else []
        return [(message.type, message.text) for message in messages]


@dataclass
class Rig(RigStores):
    """The rig of one test: its stores, under an app that serves the rig's tools."""

    tools: RigTools = field(default_factory=RigTools)


def drive_key(thread: str) -> str:
    """The Redis key of the drive lease of ``alice``'s thread ``thread`` on the durable provider."""
    return f"model-call:thread-drive:{thread_key(DURABLE, stored_thread_name('alice', thread))}"


def asking_tool(interaction_id: str, *, caller: bool = False) -> RigTool:
    """A tool that asks and pauses as the platform's ``ask`` does: only where a resume continuation is bound."""

    def ask(**_arguments: Any) -> SuspendedInteraction:
        owner = get_resume_continuation_tool()
        if owner is None:
            raise RuntimeError("async ask requires a resuming driver (no resume_continuation_tool is bound)")
        return SuspendedInteraction(
            interaction_id=interaction_id,
            expiry_at=datetime.now(UTC) + timedelta(hours=1),
            resume_owner=owner,
            interaction_ids=[interaction_id],
            caller_interaction_ids=[interaction_id] if caller else [],
        )

    return RigTool(name="ask", run=ask, description="Ask a person.", pauses=True)


def bind_rig_stores(monkeypatch: pytest.MonkeyPatch, stores: RigStores) -> None:
    """Serve the model call's stores and its model from ``stores`` for one test."""

    class _Registry:
        async def get_checkpointer(
            self, *, provider: str, conn_string: Any = None, retention: Any = None
        ) -> InMemorySaver:
            stores.opened_for.append(retention)
            return stores.savers.setdefault(provider, InMemorySaver())

    @contextlib.asynccontextmanager
    async def _client() -> AsyncIterator[Any]:
        yield stores.redis

    async def _model(provider: str, **kwargs: Any) -> ScriptedChatModel:
        stores.built_from.append((provider, kwargs))
        return stores.models.pop(0)

    async def _active(names: list[str], *, retention: Any, provider: str) -> None:
        stores.active_for.append(retention)
        stores.active.extend((provider, name) for name in names)

    async def _finished(names: list[str], *, retention: Any, provider: str) -> None:
        stores.finished_for.append(retention)
        stores.finished.extend((provider, name) for name in names)

    async def _kept(name: str, *, until: datetime, provider: str) -> None:
        stores.kept.append((provider, name, until))

    @contextlib.asynccontextmanager
    async def _lease_redis() -> AsyncIterator[Any]:
        yield _LeaseRedis(stores.redis)

    client_ctx = redis_lease.client_ctx

    def _lease_client(client_class: Any, client_settings: Any = None, **kwargs: Any) -> Any:
        if client_settings.redis_url == settings.redis_url:
            return _lease_redis()
        return client_ctx(client_class, client_settings, **kwargs)

    settings = ModelCallRedisSettings(redis_url="redis://rig")
    monkeypatch.setattr(thread_store, "mark_threads_active", _active)
    monkeypatch.setattr(thread_store, "mark_threads_finished", _finished)
    monkeypatch.setattr(thread_store, "keep_checkpoint_thread", _kept)
    monkeypatch.setattr(thread_store, "checkpoint_registry", _Registry)
    monkeypatch.setattr(thread_store, "durable_checkpoint_providers", lambda: frozenset({DURABLE}))
    monkeypatch.setattr(call_model, "get_llm_async", _model)
    monkeypatch.setattr(pause_index_module, "model_call_redis_settings", lambda: settings)
    monkeypatch.setattr(pause_index_module, "ParkIndex", functools.partial(ParkIndex, client=_client))
    monkeypatch.setattr(pause_index_module, "_index", None)
    monkeypatch.setattr(redis_lease, "client_ctx", _lease_client)
    monkeypatch.setattr(thread_lease, "model_call_redis_settings", lambda: settings)
    monkeypatch.setattr(thread_lease, "_choice", None)
    thread_lease.choose_thread_drive_lease(redis_configured=True, workers=1, execution_backend=False)
    monkeypatch.setattr(park_drivers, "_park_drivers", [])
    register_model_call_driver()


class _UnreachedIndex(ParkIndex):
    """A pause index with no Redis configured, whose client fails the test where it is reached."""

    @property
    def reachable(self) -> bool:
        return False


def without_pause_index_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave the model call with no Redis configured: a read or a write of its pause index fails the test, and a
    thread is held by the process's own lock."""
    settings = ModelCallRedisSettings(redis_url=None)

    @contextlib.asynccontextmanager
    async def _none() -> AsyncIterator[Any]:
        raise AssertionError("the pause index was reached with no Redis configured")
        yield

    monkeypatch.setattr(pause_index_module, "model_call_redis_settings", lambda: settings)
    monkeypatch.setattr(pause_index_module, "ParkIndex", functools.partial(_UnreachedIndex, client=_none))
    monkeypatch.setattr(pause_index_module, "_index", None)
    monkeypatch.setattr(thread_lease, "_choice", None)
    thread_lease.choose_thread_drive_lease(redis_configured=False, workers=1, execution_backend=False)


@contextlib.contextmanager
def rig_bound(
    monkeypatch: pytest.MonkeyPatch, stored: Mapping[str, str] | None = None, *, states: Any = None
) -> Iterator[Rig]:
    """Bind the rig for one test, its app serving the ``stored`` texts by their ids and the states facet ``states``,
    one with no unit open for ``None``; a resume inside is driven with nobody waiting for it, as one the platform
    delivers itself."""
    rig = Rig()

    async def _in_reach(app: Any, selected: Any, held: Any) -> list[str]:
        return list(selected)

    bind_rig_stores(monkeypatch, rig)
    monkeypatch.setattr("tai42_skeleton.sessions.tool_reach.tools_in_reach", _in_reach)
    monkeypatch.setattr("tai42_skeleton.tools.dispatch_gate._viewed", _in_reach)
    app = SimpleNamespace(
        tools=rig.tools,
        interactions=RigInteractions(),
        states=states if states is not None else RigStates(),
        monitoring=SimpleNamespace(active=NoOpMonitoring()),
        storage=SimpleNamespace(resource_manager=resource_manager_holding(dict(stored or {}))),
    )
    redelivery = set_drive_redelivery(True)
    try:
        with tai42_app.bound(app):
            yield rig
    finally:
        reset_drive_redelivery(redelivery)


@contextlib.asynccontextmanager
async def on_the_platform(
    monkeypatch: pytest.MonkeyPatch, manifest: dict[str, Any] | None = None
) -> AsyncIterator[Any]:
    """The platform's own app started over ``manifest``, dispatching as ``alice``, whom its authorization admits."""

    async def _admitted(*_arguments: Any) -> None:
        """The identity's authorization, admitting: who may call is not what the tests prove."""

    async with platform_app.app_context(Manifest.model_validate(manifest or {})):
        monkeypatch.setattr("tai42_skeleton.authz.execution.authorize_bound_dispatch", _admitted)
        with execution_identity_scope(CallerIdentity(user_id="alice", principal="alice", key_fingerprint="")):
            yield platform_app
