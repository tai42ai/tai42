"""Fakes for the redis-backed conversation routing-row store.

``FakeRedis`` covers the STRING + SET operations the manager calls plus the two atomic
put/delete ``eval`` scripts. Single-threaded async, so each script runs atomically.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from typing import Any, ClassVar, cast

import pytest
from fakeredis import aioredis
from tai42_contract.access_control import acting_principal
from tai42_contract.channels import ChannelDeliveryError, ReplyWindow
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.conversations import (
    CONVERSATION_DOOR_RULE,
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationMode,
    ConversationRoute,
    ConversationRouteBody,
    Person,
    PersonAddress,
    ReplyTexts,
    channel_door,
    conversation_door_kind,
)
from tai42_contract.interactions.models import MediaKind
from tai42_contract.presets import PresetBody
from tai42_contract.sessions import AgentTemplateOwnership
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolRunKind
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S, condition_holds_within_bound, park_until, poll_until
from tai42_kit.utils import render as door_contract_module
from tai42_kit.utils.data import jq_util
from tests._fakes.addressing_channels import AddressingChannel

from tai42_skeleton.app.conversations_facet import ConversationsFacet
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_tasks as delivery_tasks_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import manual_inbound as manual_inbound_module
from tai42_skeleton.conversations import mode_store as mode_store_module
from tai42_skeleton.conversations import pair_codes as pair_codes_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import redeem_throttle as throttle_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.caps import TurnCaps
from tai42_skeleton.conversations.managers.base_conversations_manager import (
    BaseConversationsManager,
    DoorFlipRefusedError,
)
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.mode_store import ConversationModeStore
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.route_ownership import RouteOwnership
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.send_models import SentMessage
from tai42_skeleton.conversations.settings import ConversationsSettings, conversations_settings
from tai42_skeleton.conversations.target_validators import TargetBindValidatorRegistry
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import route_reply as route_reply_module
from tai42_skeleton.conversations.turn import schedule as schedule_module
from tai42_skeleton.conversations.turn.unseen import ThreadUnseen
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.operations import reference_check as reference_check_module
from tai42_skeleton.operations.conversations import thread_sessions as thread_sessions_module
from tai42_skeleton.operations.conversations import threads_delete as threads_delete_module
from tai42_skeleton.operations.errors import PermissionDeniedError
from tai42_skeleton.sessions.route_turn import OpenedRouteTurn, RouteTurnOpening
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.utils import redis_lease as redis_lease_module

from .._deployment_settings import deploy_with_no_database_and_no_env_file
from .._fakes.access_control_gate import set_access_control
from .._fakes.configuration_race import Pause
from .._fakes.conversation_delivery import (
    serve_delivery_app,
    serve_manager_to_turns_and_deliveries,
    spawn_deliveries_by,
)
from .._fakes.conversation_operations import check_route_keys_by, resolve_operations_caller, serve_operations_manager
from .._fakes.hooks_manager import ManualInboundHooks
from .._fakes.in_process_compute_pool import InProcessComputePool
from .._fakes.memory_storage import InMemoryTextStorage
from .._fakes.ownership_check import admit_every_use
from .._fakes.stored_file_ownership import HeldStoredFiles, install_stored_file_ownership
from .._fakes.template_renderer import FakeTemplateRenderer
from .._interactions_store import configure_interactions_store
from .fake_record_redis import FakeRecordRedis


def rendered_user_message(user_message: TemplatedText | None) -> str:
    """The inline text an agent double receives as its ``user_message``.

    ``None`` is the no-message call shape and renders to the empty string. A
    :class:`TemplatedText` in the stored-``id`` form carries ``content is None``; the
    doubles resolve no stored resource, so that shape raises rather than reading as
    empty text and blessing a message that never arrived.
    """
    if user_message is None:
        return ""
    if user_message.content is None:
        raise ValueError(f"agent double received a stored-id templated text with no inline content: {user_message!r}")
    return user_message.content


async def _connected() -> bool:
    """A ``client_connected`` probe for the api/event doors that reports the caller still connected.

    The default the door tests use: the inline ``200`` claim is then reached exactly as a live
    request whose socket is open takes it. A gone client is modelled with a probe returning
    ``False``, a raising probe with one that raises.
    """
    return True


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> ManualInboundHooks:
    """The hooks manager every platform event is emitted on, recording them."""
    manager = ManualInboundHooks()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: manager)
    return manager


@pytest.fixture(autouse=True)
def _clear_interactions_settings_cache():
    """Isolate the interactions store the conversation delete ops now consult.

    ``delete_conversation_{thread,person,route}`` cancel every async ``ask`` parked on a
    deleted thread via ``cancel_parks_for_thread`` → ``interactions_settings()``. That accessor
    is PROCESS-cached and many sibling suites set ``INTERACTIONS_REDIS_URL``, so a *configured*
    value cached by an earlier test would make a delete op here reach for a real Redis. Clearing
    that one cache before each conversations test makes each start from the unconfigured
    interactions store its own env implies (cancel then no-ops); a test that wants the
    interactions store wired does so explicitly through the helper's ``client_ctx`` seam.

    Cleared on BOTH sides: a conversations delete op re-populates the cache with THIS suite's
    *unconfigured* value, so clearing on teardown too keeps that value from leaking FORWARD into
    a sibling suite whose autouse env sets ``INTERACTIONS_REDIS_URL`` but whose read would still
    see the stale cached singleton (the symmetric hazard this fixture guards against inbound)."""
    from tai42_skeleton.interactions.settings import interactions_settings

    interactions_settings.cache_clear()
    yield
    interactions_settings.cache_clear()


class FakeRedis:
    def __init__(self) -> None:
        self._strings: dict[str, str] = {}
        self._sets: dict[str, set[str]] = {}
        #: The route thread indexes (keyspace 8) the put script reads its door-flip
        #: refusal from: ``{route_threads_key: thread count}``.
        self.threads_held: dict[str, int] = {}

    # -- direct surface the manager reads ------------------------------------
    async def get(self, key: str) -> str | None:
        return self._strings.get(key)

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [self._strings.get(k) for k in keys]

    async def smembers(self, key: str) -> set[str]:
        return set(self._sets.get(key, set()))

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        """Emulate the atomic put/delete Lua scripts by their marker comment.

        Signature-compatible with ``redis.eval(script, numkeys, *keys, *args)``.
        """
        if "conversations:route:put:atomic" in script:
            names_key, route_key, threads_key, version_key, kind_key, route_name, route_json, kind, token = (
                keys_and_args
            )
            existing = self._strings.get(route_key)
            if existing is not None:
                stored_kind = self._strings.get(kind_key)
                held = self.threads_held.get(threads_key, 0)
                if stored_kind != kind and held > 0:
                    return [held, json.loads(existing)["door"]]
            self._strings[route_key] = route_json
            self._strings[kind_key] = kind
            self._sets.setdefault(names_key, set()).add(route_name)
            self._strings[version_key] = token
            return 1 if existing is not None else 0
        if "conversations:route:delete:atomic" in script:
            names_key, route_key, version_key, kind_key, route_name, token = keys_and_args
            removed = 1 if self._strings.pop(route_key, None) is not None else 0
            self._strings.pop(kind_key, None)
            self._sets.get(names_key, set()).discard(route_name)
            self._strings[version_key] = token
            return removed
        raise NotImplementedError("FakeRedis.eval only emulates the put/delete route scripts")


# -- routing-operation test doubles + the standard happy-path environment ---------------------
#
# Shared by the route-CRUD and thread/person-delete operation suites: a dict-backed manager that
# admits ``_require_backend``, the agent/tool registries the create door checks a target against,
# and the ``wired`` fixture that binds them alongside a pass-role key bind.


class RoutingRowsManager(BaseConversationsManager):
    """A durable, dict-backed routing-row store with nothing behind it; ``rows`` holds every write,
    so a refused write can be shown to have stored nothing."""

    @property
    def durable(self) -> bool:
        return True

    def __init__(self) -> None:
        super().__init__(ConversationsSettings())
        self.rows: dict[str, ConversationRoute] = {}

    async def rewrite_route(self, route: ConversationRoute) -> bool:
        if route.route_name not in self.rows:
            return False
        self.rows[route.route_name] = route
        return True

    async def put_route(self, route: ConversationRoute) -> bool:
        created = route.route_name not in self.rows
        self.rows[route.route_name] = route
        return created

    async def get_route(self, route_name: str) -> ConversationRoute | None:
        return self.rows.get(route_name)

    async def route_ownership(self, route_name: str) -> RouteOwnership | None:
        row = await self.get_route(route_name)
        return None if row is None else RouteOwnership.model_validate(row.model_dump())

    async def delete_route(self, route_name: str) -> bool:
        return self.rows.pop(route_name, None) is not None

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return dict(self.rows), 0


class _DictManager(RoutingRowsManager):
    """A dict-backed routing-row store standing in for the redis manager (it is NOT the
    in-memory 501 manager, so ``_require_backend`` admits it).

    It mirrors each row into the record store's redis, where the real manager keeps it:
    the record create reads the routing row there to decide whether the route still routes,
    and the real ``put_route`` refuses a door-kind flip of a route holding threads in the same step
    as the write, so this stand-in owes the same refusal."""

    def __init__(self, redis: FakeRecordRedis) -> None:
        super().__init__()
        self._redis = redis

    async def put_route(self, route: ConversationRoute) -> bool:
        existing = self.rows.get(route.route_name)
        if existing is not None and conversation_door_kind(existing.door) != conversation_door_kind(route.door):
            held = await self._redis.zcard(self.settings.keyspace.route_threads_key(route.route_name))
            if held:
                raise DoorFlipRefusedError(route.route_name, existing.door, route.door, held)
        created = route.route_name not in self.rows
        self.rows[route.route_name] = route
        self._redis.seed_route(route.route_name)
        return created

    async def delete_route(self, route_name: str) -> bool:
        self._redis.drop_route(route_name)
        return self.rows.pop(route_name, None) is not None


def serve_stores[M: BaseConversationsManager](manager: M, **stores: object) -> M:
    """Have ``manager``'s named store accessors serve the given doubles; an unknown accessor name is refused."""
    for name, store in stores.items():
        if not isinstance(getattr(type(manager), name, None), cached_property):
            raise AttributeError(f"{type(manager).__name__} has no store accessor {name!r}")
        setattr(manager, name, store)
    return manager


@dataclass
class ResolvedCaller:
    """The caller the conversations operations resolve: its account id and whether it is an admin."""

    caller_id: str | None
    is_admin: bool


def resolve_caller_as(monkeypatch: pytest.MonkeyPatch, caller: ResolvedCaller) -> None:
    """Make ``caller`` the caller every conversations operation resolves."""

    async def _resolve() -> ResolvedCaller:
        return caller

    resolve_operations_caller(monkeypatch, _resolve)


async def hold_thread_turn(caps: TurnCaps, thread_id: str, holding: asyncio.Event, release: asyncio.Event) -> None:
    """Run a turn on ``thread_id`` that sets ``holding`` once it holds the thread and ends at ``release``."""
    caps.reserve_thread_slot(thread_id)
    async with caps.run_reserved(thread_id):
        holding.set()
        await park_until(release)


def store_on_fake_redis[S](
    monkeypatch: pytest.MonkeyPatch, fake: object, store_class: Callable[[ConversationsSettings], S]
) -> S:
    """A ``store_class`` on default settings whose module's ``client_ctx`` yields ``fake``."""
    monkeypatch.setattr(sys.modules[store_class.__module__], "client_ctx", client_ctx_yielding(fake))
    return store_class(ConversationsSettings())


def serve_record_store_client(monkeypatch: pytest.MonkeyPatch, client_context: Callable[..., Any]) -> None:
    """Have ``client_context`` answer the client of every module the record store is composed of."""
    for part in ConversationRecordStore.__mro__:
        module = sys.modules[part.__module__]
        if hasattr(module, "client_ctx"):
            monkeypatch.setattr(module, "client_ctx", client_context)


def record_store_on_fake_redis(monkeypatch: pytest.MonkeyPatch, fake: object) -> ConversationRecordStore:
    """The record store on default settings, every part of it reading ``fake``."""
    serve_record_store_client(monkeypatch, client_ctx_yielding(fake))
    return _store()


@asynccontextmanager
async def lua_redis_serving(monkeypatch: pytest.MonkeyPatch, module: object) -> AsyncIterator[aioredis.FakeRedis]:
    """A ``fakeredis[lua]`` client that ``module``'s ``client_ctx`` yields, closed on exit."""
    client = aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(module, "client_ctx", client_ctx_yielding(client))
    try:
        yield client
    finally:
        await client.aclose()


def fixed_settings(settings: ConversationsSettings) -> Callable[[], ConversationsSettings]:
    """A settings source that always returns ``settings``, for a caps or lease built outside the singleton."""
    return lambda: settings


def durable_manager(**stores: object) -> RedisConversationsManager:
    """The real durable manager over the current settings, its named store accessors served by ``stores``."""
    manager = RedisConversationsManager(conversations_settings())
    serve_stores(manager, **stores)
    return manager


def _plain_tool(name: str) -> Any:
    """A FunctionTool named ``name`` — a base (non-preset) tool for the fake registry."""
    from fastmcp.tools import Tool

    return Tool.from_function(lambda x: x, name=name)


def _model_call_face_tool() -> Any:
    """A base tool shaped as the model call's face: it takes its ``input`` and its ``thread``."""
    from fastmcp.tools import Tool

    def model_call(input: dict[str, Any] | None = None, thread: str | None = None) -> str:  # noqa: A002
        return ""

    return Tool.from_function(model_call, name=MODEL_CALL_BASE)


def _preset_tool(base: Any, name: str) -> Any:
    """A TransformedTool named ``name`` over ``base`` — a preset for the fake registry.

    Walks ``parent_tool`` back to ``base`` exactly as a live preset does, so the bind check's
    owner resolution reaches the base tool a preset is built on.
    """
    from fastmcp.tools import Tool

    return Tool.from_tool(base, name=name)


#: The base tool of the fake registry that declares the ``model-call`` run kind, as the model call's face does.
MODEL_CALL_BASE = "model_call"


class _OpsFakeTools:
    def __init__(self, tools: dict[str, Any], branches: dict[str, str] | None = None) -> None:
        self._tools = tools
        # Each extension branch in ``tools`` with the tool it was produced from.
        self._branches = dict(branches or {})
        self._delete_referees: list[Any] = []

    async def run_kind(self, key: str) -> ToolRunKind:
        from fastmcp.tools.tool_transform import TransformedTool

        tool = self._tools.get(key)
        while isinstance(tool, TransformedTool):
            tool = tool.parent_tool
        return "model-call" if tool is not None and tool.name == MODEL_CALL_BASE else "tool"

    async def get_tool(self, key: str) -> object:
        from tai42_skeleton.tools.binding import UnknownToolError

        tool = self._tools.get(key)
        if tool is None:
            raise UnknownToolError(key)
        return tool

    async def get_tools(self) -> dict[str, Any]:
        return dict(self._tools)

    async def has_tool(self, key: str) -> bool:
        return key in self._tools

    def branches_of(self, base: str) -> list[str]:
        return [branch for branch, origin in self._branches.items() if origin == base]

    def base_of(self, name: str) -> str:
        return self._branches.get(name, name)

    def register_delete_referee(self, referee: Any) -> None:
        self._delete_referees.append(referee)

    def delete_referees(self) -> list[Any]:
        return list(self._delete_referees)


class _FakeStorage:
    def __init__(self, resource_manager: FakeTemplateRenderer, provider: InMemoryTextStorage) -> None:
        self.resource_manager = resource_manager
        self.provider = provider


class _OpsFakePresetStore:
    """The slice of the preset store the bound-routes re-check reads; this suite holds no presets."""

    async def get_active_body(self, name: str) -> Any:
        from tai42_contract.presets.errors import PresetNotFoundError

        raise PresetNotFoundError(name)


class _OpsFakePresets:
    """The ``app.presets`` slice the bound-routes re-check reads: the active population + the store."""

    def __init__(self) -> None:
        self.store = _OpsFakePresetStore()

    async def list_active_bodies(self) -> dict[str, Any]:
        return {}


class _OpsFakePresetManager:
    """The ``app.preset_manager`` slice over the registry's presets, each a transformed tool; none is quarantined."""

    def __init__(self, tools: dict[str, Any]) -> None:
        self._tools = tools

    def is_registered(self, name: str) -> bool:
        from fastmcp.tools.tool_transform import TransformedTool

        return isinstance(self._tools.get(name), TransformedTool)

    def get_spec(self, name: str) -> PresetBody:
        return PresetBody(base_tool=self._tools[name].parent_tool.name, description="d")

    def is_quarantined(self, _name: str) -> bool:
        return False


class _OpsFakeApp:
    def __init__(
        self,
        tools: dict[str, Any],
        by_id: dict[str, str] | None = None,
        branches: dict[str, str] | None = None,
    ) -> None:
        from tai42_skeleton.app.facets import StatesFacet
        from tai42_skeleton.states.service import StatesService

        self.tools = _OpsFakeTools(tools, branches)
        self.channels = _FakeChannels(FakeChannel())
        self.presets = _OpsFakePresets()
        self.preset_manager = _OpsFakePresetManager(tools)
        self._target_validator_registry = TargetBindValidatorRegistry()
        self.conversations = ConversationsFacet(self)  # pyright: ignore[reportArgumentType]
        # The provider holds what the resource manager serves, so the stored-id check finds it.
        self.storage = _FakeStorage(FakeTemplateRenderer(by_id or {}), InMemoryTextStorage(dict(by_id or {})))
        # The ``app.states`` seam the widened thread/person delete ops reach to forget a
        # forgotten subject's declared state. Inert while the states feature is unconfigured
        # (the delete's state-erase step no-ops then); a test that wires the fake state store
        # drives it through this real service.
        self._states_service = StatesService()
        self.states = StatesFacet(self)  # pyright: ignore[reportArgumentType]

    def target_validator(self, target_kind, target_name):
        return self._target_validator_registry.get(target_kind, target_name)


def fail_person_state_erase_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The person erase's state step raises on its first call, as an unreachable states store
    does; every later call runs the real step."""
    real = threads_delete_module._erase_person_state
    calls: list[str] = []

    async def _failing_once(*args, **kwargs):
        calls.append("state")
        if len(calls) == 1:
            raise RuntimeError("the states store is unreachable")
        return await real(*args, **kwargs)

    monkeypatch.setattr(threads_delete_module, "_erase_person_state", _failing_once)


def install_send_channel[C: AddressingChannel](monkeypatch: pytest.MonkeyPatch, channel: C) -> C:
    """Answer every ``notify_user`` channel lookup with ``channel``; answers it."""
    monkeypatch.setattr(notify_module, "resolve_channel", lambda name: channel)
    return channel


@pytest.fixture
def delivery_spawns_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Close every coroutine the delivery machine would spawn, unrun: no delivery or grace
    confirmation runs in the background."""
    spawn_deliveries_by(monkeypatch, lambda coro: coro.close())


@pytest.fixture
def jq_on_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Evaluate every jq expression in this process, on the test's loop, instead of in a compute worker."""
    monkeypatch.setattr(jq_util, "compute_pool", InProcessComputePool)


@pytest.fixture
def redis_conversations_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure the conversations Redis backend, so the durable stores construct."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")


@pytest.fixture
def line_record_redis(redis_conversations_backend: None) -> FakeRecordRedis:
    """A record redis whose routing table holds the ``line`` route: a create writes the thread
    indexes only while its route still routes."""
    fake = FakeRecordRedis()
    fake.seed_route("line")
    return fake


@pytest.fixture
def line_record_store(monkeypatch: pytest.MonkeyPatch, line_record_redis: FakeRecordRedis) -> ConversationRecordStore:
    """The record store on ``line_record_redis``, the ``line`` route standing."""
    serve_routes(monkeypatch, _channel_route())
    return record_store_on_fake_redis(monkeypatch, line_record_redis)


@pytest.fixture
def record_redis(monkeypatch) -> FakeRecordRedis:
    """The answer/record store's redis, behind the ops that reach the thread indexes and the person rows."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    ctx = client_ctx_yielding(fake)
    serve_record_store_client(monkeypatch, ctx)
    monkeypatch.setattr(redis_lease_module, "client_ctx", ctx)
    monkeypatch.setattr(persons_module, "client_ctx", ctx)
    return fake


def _areturn(value: object) -> Callable[..., Awaitable[object]]:
    """An async callable answering ``value`` whatever it is called with."""

    async def answer(*_args: object, **_kwargs: object) -> object:
        return value

    return answer


#: The agent templates the store holds for these tests: an ``agent``-kind route's targets.
AGENT_TEMPLATES = frozenset({"relay", "mute", "asker", "echo", "assistant"})


class _WritersOwnTemplates:
    """The template store's read of its records by name: :data:`AGENT_TEMPLATES`, each the writer's own."""

    async def ownership_named(self, names: Collection[str]) -> list[tuple[str, AgentTemplateOwnership]]:
        owned = AgentTemplateOwnership(owner=acting_principal() or "root")
        return [(name, owned) for name in sorted(AGENT_TEMPLATES & set(names))]


@pytest.fixture(autouse=True)
def _templates_and_no_sessions_of_a_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The template store holds :data:`AGENT_TEMPLATES`; no agent route's address has opened a session."""
    monkeypatch.setattr(reference_check_module, "agent_template_store", _WritersOwnTemplates)
    monkeypatch.setattr(thread_sessions_module, "map_entry", _areturn(None))


@pytest.fixture
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """No skeleton database is configured."""
    deploy_with_no_database_and_no_env_file(monkeypatch)


@pytest.fixture
def wired(monkeypatch, record_redis):
    """Wire a dict-backed manager, a pass-role bind that returns a fingerprint and a tool
    registry holding ``echo-tool`` — the standard happy-path environment."""
    manager = _DictManager(record_redis)
    serve_operations_manager(monkeypatch, lambda: manager)

    async def _bindable(caller, kind, runs_as, *, owner):
        return "fp-derived"

    async def _caller():
        return object()

    check_route_keys_by(monkeypatch, _bindable)
    resolve_operations_caller(monkeypatch, _caller)
    # The deployment's own principal owns every route these tests write: access control off for the ownership rule.
    set_access_control(monkeypatch, enable=False)

    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    # A tool registry of base tools, presets over them and an extension branch of a preset (so the bind
    # check's owner resolution walks to the base).
    echo_tool = _plain_tool("echo-tool")
    model_call_tool = _model_call_face_tool()
    tools = {
        "echo-tool": echo_tool,
        "other-tool": _plain_tool("other-tool"),
        "echo-preset": _preset_tool(echo_tool, "echo-preset"),
        MODEL_CALL_BASE: model_call_tool,
        "call-preset": _preset_tool(model_call_tool, "call-preset"),
        "call-preset_exta": _plain_tool("call-preset_exta"),
        "outer-preset": _preset_tool(_plain_tool("call-preset_exta"), "outer-preset"),
        **{name: _plain_tool(name) for name in ("relay", "mute")},
    }
    app = _OpsFakeApp(
        tools,
        by_id={"route-payload": "{message: .message}", "route-reply": ".result.reply // null"},
        branches={"call-preset_exta": "call-preset"},
    )
    monkeypatch.setattr(instance, "_app", app)
    # Every object the fake app's provider holds is a stored file a write may name.
    install_stored_file_ownership(monkeypatch, HeldStoredFiles(app.storage.provider))
    # The create door renders a tool route's payload/reply jq slots through the bound
    # resource manager before compiling them, so bind the same fake as ``tai42_app``.
    with tai42_app.bound(app):
        yield manager


# -- the parked-ask cascade harness ----------------------------------------------------------
#
# A conversation thread/person/route delete must cascade-cancel every async ``ask`` parked
# on the affected thread, or the deletion orphans the park: its expiry reaper later fires a
# continuation into the now-deleted thread and its channel correlation stays muted until the
# deadline. These wire the ``ask`` interactions store the delete-op cascade reaches and
# assert a park's state, its ``pending:expiry`` member and the reverse index after the op.


@pytest.fixture
def interactions_parks(monkeypatch):
    """Wire the ``ask`` interactions store the delete-op cascade reaches to a fake
    Redis, and return ``(store, fake)`` so a test can seed a park bound to a thread and
    assert it was cancelled. Mirrors the async-park store harness the interactions suite
    uses (fakeredis via the helper's ``client_ctx`` seam)."""
    from tai42_skeleton.interactions import helper as interactions_helper
    from tai42_skeleton.interactions.settings import InteractionsSettings
    from tai42_skeleton.interactions.store import InteractionStore

    from .._fakes.interactions_redis import FakeRedis as InteractionsFakeRedis

    configure_interactions_store(monkeypatch)
    fake = InteractionsFakeRedis()

    _ctx = client_ctx_yielding(fake)

    settings = InteractionsSettings()
    monkeypatch.setattr(interactions_helper, "client_ctx", _ctx)
    monkeypatch.setattr(interactions_helper, "interactions_settings", lambda: settings)
    return InteractionStore(settings.key_prefix), fake


async def _seed_park(store, fake, *, interaction_id: str, group_id: str, thread_id: str) -> None:
    """Persist one async park bound to ``thread_id`` in the fake interactions store — the
    exact ``add`` the ``ask`` async branch performs, carrying the thread id."""
    from datetime import UTC, datetime, timedelta

    from tai42_contract.interactions import AnswerFormat, InteractionRequest

    now = datetime.now(UTC)
    expiry = now + timedelta(hours=1)
    request = InteractionRequest(
        interaction_id=interaction_id,
        group_id=group_id,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(interaction_id),
        created_at=now,
        timeout_at=expiry,
        mode="async",
        continuation_tool="resume_tool",
        continuation_identity="svc-key",
        expiry_at=expiry,
    )
    await store.add(fake, request, idle_ttl=86400, continuation_fingerprint="fp-1", thread_id=thread_id)


async def _assert_park_cancelled(store, fake, *, interaction_id: str, thread_id: str) -> None:
    from datetime import UTC, datetime, timedelta

    # The park's state is gone, its expiry member dropped (reaper fires nothing for it), and
    # the thread reverse index cleared.
    assert await store.get_state(fake, interaction_id) is None
    assert interaction_id not in await store.due_expiries(fake, datetime.now(UTC) + timedelta(days=1))
    assert await fake.smembers(store.thread_parks_key(thread_id)) == set()


# -- shared turn-engine test harness -----------------------------------------
# The fakes, route builders, wiring and settle helpers the turn-split test modules share.
# Turn symbols are patched at their owning submodule so a caller reading the name through
# that module at call time sees the double.

_TURN_LOGGER = "tai42_skeleton.conversations.turn"

# The reply window a turn carries when its channel reports none: what a test driving a turn seam
# directly hands it.
NO_REPLY_WINDOW = ReplyWindow(state="none", closes_at=None)

# The unseen block a turn carries when nothing on its thread is unseen: what a test driving a turn
# seam directly hands it.
NO_UNSEEN = ThreadUnseen(records=[], truncated=False, target=("tool", "echo"), projected=(), lines=())


async def opened_route_turn(opening: RouteTurnOpening) -> OpenedRouteTurn:
    """The route's turn opened on ``opening``, whose route builds an input."""
    opened = await RouteTurns().open(opening)
    assert opened is not None, "the route's start program built no input"
    return opened


class DeclaresNoRunKind:
    """A tool registry fake whose tools declare no run kind: every dispatch starts a ``tool`` run."""

    async def run_kind(self, key: str) -> ToolRunKind:
        return "tool"


class EchoTool(DeclaresNoRunKind):
    """A tool registry whose tool records each dispatch as ``(message, thread)`` in ``calls`` — the thread its door
    context carries — and answers ``reply``, or echoes the message when it is ``None``."""

    def __init__(self, *, reply: str | None = None) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self._reply = reply

    async def answer(self, message: str) -> str:
        """The tool's answer to ``message``."""
        return f"echo: {message}" if self._reply is None else self._reply

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        context = current_state_context()
        self.calls.append((arguments["message"], context.thread if context is not None else None))
        return await self.answer(arguments["message"])


def serve_tool(monkeypatch: pytest.MonkeyPatch, tools: DeclaresNoRunKind) -> None:
    """Have every tool turn dispatch through ``tools``, the app's registry answering its run kinds.

    The turn also reads the target's run kind from the app's own registry, which answers on a thread: a wait the
    virtual clock cannot fast-forward.
    """
    from tai42_skeleton.app import instance

    monkeypatch.setattr(accessors_module, "_tools", lambda: tools)
    monkeypatch.setattr(instance.app.tools, "run_kind", tools.run_kind)


#: The installation's answer retention, what a store writer is handed for a route that sets none of its own.
RETENTION: int = ConversationsSettings.model_fields["answer_retention_ttl_seconds"].default


class FakeManager(BaseConversationsManager):
    """A durable manager over fixed routing rows; its accessors serve the real stores on the faked Redis."""

    def __init__(self, *routes: ConversationRoute) -> None:
        super().__init__(conversations_settings())
        self._routes = {r.route_name: r for r in routes}

    @property
    def durable(self) -> bool:
        return True

    async def rewrite_route(self, route: ConversationRoute) -> bool:
        if route.route_name not in self._routes:
            return False
        self._routes[route.route_name] = route
        return True

    async def put_route(self, route: ConversationRoute) -> bool:
        created = route.route_name not in self._routes
        self._routes[route.route_name] = route
        return created

    async def delete_route(self, route_name: str) -> bool:
        return self._routes.pop(route_name, None) is not None

    async def list_routes(self):
        return dict(self._routes), 0

    async def get_route(self, name: str):
        return self._routes.get(name)

    async def route_ownership(self, route_name: str) -> RouteOwnership | None:
        row = await self.get_route(route_name)
        return None if row is None else RouteOwnership.model_validate(row.model_dump())


def serve_routes(monkeypatch: pytest.MonkeyPatch, *routes: ConversationRoute) -> FakeManager:
    """Have the conversations manager every store and delivery resolves a route through hold ``routes``."""
    manager = FakeManager(*routes)
    serve_manager_to_turns_and_deliveries(monkeypatch, manager)
    return manager


class FakeChannel(AddressingChannel):
    # A neutral fixture channel declares its OWN outbound split cap through the generic
    # ``max_message_chars`` seam (no skeleton per-channel table) — the conversation-delivery machine
    # reads it off the channel when no operator override is set. ``int | None`` so a subclass can
    # model a channel that declares no cap.
    max_message_chars: ClassVar[int | None] = 1600

    def __init__(self) -> None:
        self.sends: list = []

    async def notify(self, notification):
        self.sends.append(notification)
        return self.outcome(notification, [f"out-{len(self.sends)}"])


class _FakeChannels:
    def __init__(self, channel: AddressingChannel) -> None:
        self._channel = channel

    def get(self, name: str) -> AddressingChannel:
        return self._channel

    def names(self) -> list[str]:
        """The channel names the fixture serves: the ones the route fixtures name."""
        return ["telegram", "twilio"]


class _FakeApp:
    def __init__(self, channel: AddressingChannel) -> None:
        self.channels = _FakeChannels(channel)


class _FakeTemplateStorage:
    def __init__(self, resource_manager: FakeTemplateRenderer) -> None:
        self.resource_manager = resource_manager


class _FakeTemplateApp:
    def __init__(self, by_id: dict[str, str] | None = None) -> None:
        self.storage = _FakeTemplateStorage(FakeTemplateRenderer(by_id or {}))


#: A value of its own for each installation setting a route may set.
ROUTE_OWN_SETTINGS: dict[str, Any] = {
    "answer_retention_ttl_seconds": 86400,
    "sync_wait_max_seconds": 20,
    "working_signal_max_seconds": 0,
    "max_outbound_chunks": 3,
    "pair_code_ttl_seconds": 120,
    "owed_greeting_ttl_seconds": 600,
}


def _channel_route(
    route_name: str = "line",
    our_identity: str = "+15550001111",
    *,
    channel: str = "twilio",
    target_kind: ConversationTargetKind = "agent",
    initial_mode: ConversationMode = "agent",
    turns_per_hour_override: int | None = None,
    reply_texts: ReplyTexts | None = None,
    locale: str | None = None,
    **own: Any,
) -> ConversationRoute:
    """A stored route row; ``own`` holds its own values over the installation's settings."""
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door=channel_door(channel),
        target_kind=target_kind,
        target_name="echo",
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
        initial_mode=initial_mode,
        turns_per_hour_override=turns_per_hour_override,
        reply_texts=reply_texts,
        locale=locale,
        **own,
    )


def _api_route(
    route_name: str = "chat",
    *,
    target_kind: ConversationTargetKind = "agent",
    initial_mode: ConversationMode = "agent",
    turns_per_hour_override: int | None = None,
    reply_texts: ReplyTexts | None = None,
    locale: str | None = None,
    **own: Any,
) -> ConversationRoute:
    """A stored route row; ``own`` holds its own values over the installation's settings."""
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind=target_kind,
        target_name="echo",
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
        initial_mode=initial_mode,
        turns_per_hour_override=turns_per_hour_override,
        reply_texts=reply_texts,
        locale=locale,
        **own,
    )


def deployment_api_route(name: str = "chat", **over: Any) -> ConversationRoute:
    """An api route the deployment owns, validated as a stored routing-row body; ``over`` replaces any field."""
    fields: dict[str, Any] = {
        "route_name": name,
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
        "runs_as_fingerprint": "fp-1",
        "callback_secret": "sec-1",
    }
    fields.update(over)
    return ConversationRouteBody.model_validate({"owner": "deployment", **fields}).root


def conversations_router():
    """The conversations router module; where no test on the worker left it loaded, its import registers its routes
    on the offline spec harness, whatever app the test serves as the process app."""
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app.route_registry.scan import _SpecApp

    with tai42_app.bound(_SpecApp()):
        from tai42_skeleton.routers import conversations as router

    return router


def _api_route_no_callback(route_name: str = "chat") -> ConversationRoute:
    """A poll-only api route to the ``echo`` tool: no callback declared, so it carries no signing secret and its
    answer is read back from the poll door."""
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo",
        runs_as="svc",
        callback_url=None,
        callback_secret=None,
        runs_as_fingerprint="fp-1",
    )


def person_address(
    address: str,
    *,
    door: str = "channel:twilio",
    routes: tuple[str, ...] = ("line",),
    our_identity: str | None = "+15550001111",
) -> PersonAddress:
    """``address`` at ``door`` on ``routes``, linked now; a channel door's address carries ``our_identity``."""
    return PersonAddress(
        door=door,
        routes=list(routes),
        our_identity=our_identity if door.startswith("channel:") else None,
        address=address,
        linked_at=datetime.now(UTC),
    )


def standing_person(person_id: str, *routes: str, target_name: str = "relay") -> Person:
    """A person of agent ``target_name`` linked by one channel address that wrote under ``routes``."""
    return Person(
        person_id=person_id,
        target_kind="agent",
        target_name=target_name,
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=list(routes),
                our_identity="+15550001111",
                address=f"+{person_id}",
                linked_at=datetime.now(UTC),
            )
        ],
    )


def sent(*provider_message_ids: str) -> list[SentMessage]:
    """One sent message of a plain-text answer carrying ``provider_message_ids``."""
    return [SentMessage(part=0, chars=0, provider_message_ids=list(provider_message_ids))]


def sent_ids(record: ConversationRecord) -> list[str]:
    """Every provider id ``record``'s sent messages carry, in send order."""
    return [pid for sent in record.sends for pid in sent.provider_message_ids]


def route_of(record: ConversationRecord) -> ConversationRoute:
    """The route a writer holds for ``record``: its route name, door and identity."""
    if record.door.startswith("channel:"):
        return ChannelConversationRoute(
            owner="svc",
            route_name=record.route_name,
            door=record.door,
            target_kind="agent",
            target_name="echo",
            runs_as="svc",
            our_identity=record.our_identity or "+15550001111",
            runs_as_fingerprint="fp-1",
        )
    return ApiConversationRoute(
        owner="svc",
        route_name=record.route_name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        callback_url=None,
        callback_secret=None,
        runs_as_fingerprint="fp-1",
    )


async def create_record(
    store: Any,
    record: ConversationRecord,
    *,
    route: ConversationRoute | None = None,
    **kwargs: Any,
) -> str:
    """Create ``record`` through ``store`` as a door does: under its route."""
    return await store.create_record(record, route=route if route is not None else route_of(record), **kwargs)


@asynccontextmanager
async def media_meta_on_fakeredis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The inbound-media meta store's ``client_ctx`` pointed at a fresh ``fakeredis[lua]`` client, closed after."""
    from fakeredis import aioredis

    from tai42_skeleton.conversations import media_meta as media_meta_module

    client = aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(media_meta_module, "client_ctx", client_ctx_yielding(client))
    try:
        yield client
    finally:
        await client.aclose()


def media_blob(media_id: str) -> str:
    """The storage path of the media ``media_id``'s bytes."""
    return f"inbound-media/{media_id}"


async def put_media_meta(
    store: InboundMediaMetaStore,
    media_id: str,
    *,
    pending: bool,
    bound_record_id: str | None,
    expiry_at: float,
) -> None:
    """Store the meta record of an image ``media_id`` held by the web channel's ``sess-1``, its bytes at
    ``media_blob(media_id)``."""
    await store.put(
        media_id,
        mime="image/png",
        size=42,
        sha256="abc",
        filename="pic.png",
        kind=MediaKind.IMAGE,
        storage_path=media_blob(media_id),
        pending=pending,
        owner_channel_id="web",
        owner_participant_identity="sess-1",
        bound_record_id=bound_record_id,
        expiry_at=expiry_at,
    )


def _expr(text: str | None) -> TemplatedText | None:
    """A route jq slot as an inline templated text, or ``None`` when omitted."""
    return TemplatedText(content=text) if text is not None else None


def _tool_channel_route(
    route_name: str = "tool-line",
    our_identity: str = "+15550001111",
    *,
    target_name: str = "echo-tool",
    start_expr: str | None = None,
    reply_expr: str | None = None,
    reply_texts: ReplyTexts | None = None,
    locale: str | None = None,
) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door="channel:twilio",
        target_kind="tool",
        target_name=target_name,
        start_expr=_expr(start_expr),
        reply_expr=_expr(reply_expr),
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
        reply_texts=reply_texts,
        locale=locale,
    )


def _tool_api_route(
    route_name: str = "tool-api",
    *,
    target_name: str = "echo-tool",
    start_expr: str | None = None,
    reply_expr: str | None = None,
    reply_texts: ReplyTexts | None = None,
    locale: str | None = None,
) -> ConversationRoute:
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="tool",
        target_name=target_name,
        start_expr=_expr(start_expr),
        reply_expr=_expr(reply_expr),
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
        reply_texts=reply_texts,
        locale=locale,
    )


class _FakeTools(DeclaresNoRunKind):
    """A tool registry whose ``run_tool`` returns whatever a supplied callable produces from
    the dispatched kwargs, awaited where it is awaitable — the stateless dispatch the tool-target turn drives."""

    def __init__(self, fn) -> None:
        self.fn = fn
        self.calls: list[dict] = []
        # The extras mapping each dispatch carried, in call order (a door's ``extras_expr`` result).
        self.extras: list = []
        self.retries: list = []

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None):
        self.calls.append({"key": key, "arguments": arguments, "offload_sync": offload_sync})
        self.extras.append(extras)
        self.retries.append(retry)
        result = self.fn(arguments)
        return await result if inspect.isawaitable(result) else result


def echo(kwargs: dict) -> str:
    """An echo tool's answer: the message echoed."""
    return f"echo: {kwargs['message']}"


def _wire_tool(monkeypatch, fn) -> _FakeTools:
    tools = _FakeTools(fn)
    serve_tool(monkeypatch, tools)
    return tools


@asynccontextmanager
async def _fake_bind(runs_as, *, bound_fingerprint, door, owner=None):
    yield CallerIdentity(user_id=runs_as)


@asynccontextmanager
async def denying_bind(runs_as, *, bound_fingerprint, door, owner=None):
    """An execution-identity bind that refuses every key."""
    raise PermissionDeniedError("the key carries no authority")
    yield  # pragma: no cover - makes this an async generator


@dataclass
class LuaEnv:
    """The conversations stores over one Lua-executing fake Redis, behind the real durable manager."""

    redis: Any
    manager: RedisConversationsManager

    @property
    def store(self) -> ConversationRecordStore:
        return self.manager.records

    async def seed_person(self, person: Person) -> None:
        """Plant ``person``'s row and its address→person index mappings the way the person store writes them."""
        from tai42_skeleton.conversations.persons import _address_key_of

        settings = self.store.settings
        await self.redis.set(settings.keyspace.person_key(person.person_id), person.model_dump_json())
        index_key = settings.keyspace.person_index_key(person.target_kind, person.target_name)
        for address in person.addresses:
            await self.redis.hset(index_key, _address_key_of(address), person.person_id)


async def sending_ids(lua_env: LuaEnv) -> list[tuple[str, float]]:
    """The ``sending`` index members with their settle-deadline scores."""
    key = lua_env.store.settings.keyspace.status_index_key(DeliveryStatus.SENDING.value)
    return await lua_env.redis.zrange(key, 0, -1, withscores=True)


async def send_records(lua_env: LuaEnv) -> list[ConversationRecord]:
    """Every send record standing in the store."""
    records = []
    for key in await lua_env.redis.keys(f"{lua_env.store.settings.prefix}:record:*"):
        record = await lua_env.store.get_record(key.rsplit(":", 1)[1])
        if record is not None and record.origin == "send":
            records.append(record)
    return records


async def past_deadline(lua_env: LuaEnv, message_id: str) -> None:
    """Move a ``sending`` row's settle deadline into the past."""
    key = lua_env.store.settings.keyspace.status_index_key(DeliveryStatus.SENDING.value)
    await lua_env.redis.zadd(key, {message_id: time.time() - 1})


async def keys_naming(lua_env: LuaEnv, message_id: str) -> set[str]:
    """Every message-ref, keyspace-3, ask and in-flight key whose value names ``message_id``, by a prefix scan."""
    settings = lua_env.store.settings
    prefixes = (
        settings.keyspace.message_ref_key_prefix,
        settings.keyspace.outbound_index_key_prefix,
        settings.keyspace.ask_send_key_prefix,
        f"{settings.prefix}:route_sending:",
    )
    found: set[str] = set()
    for prefix in prefixes:
        async for key in lua_env.redis.scan_iter(match=f"{prefix}*"):
            kind = await lua_env.redis.type(key)
            if kind == "list":
                hit = message_id in await lua_env.redis.lrange(key, 0, -1)
            elif kind == "set":
                hit = bool(await lua_env.redis.sismember(key, message_id))
            else:
                hit = await lua_env.redis.get(key) == message_id
            if hit:
                found.add(key)
    return found


async def owned_keys(lua_env: LuaEnv, message_id: str) -> list[str]:
    """The key names on the record row's ``owned_keys`` field."""
    raw = await lua_env.redis.hget(lua_env.store.settings.keyspace.record_key(message_id), "owned_keys")
    return json.loads(raw) if raw else []


class GatedChannel(FakeChannel):
    """A channel whose ``notify`` waits on ``release`` and runs ``during`` while it waits."""

    async def deliver(self, delivery):
        raise NotImplementedError

    def __init__(self, during=None) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.during = during
        self.seen = None

    async def notify(self, notification):
        self.entered.set()
        if self.during is not None:
            self.seen = await self.during()
        await park_until(self.release)
        return await super().notify(notification)


class RaisingGatedChannel(GatedChannel):
    """A gated channel whose released send is refused by the medium."""

    async def notify(self, notification):
        self.entered.set()
        await park_until(self.release)
        raise ChannelDeliveryError("the medium refused the send", retryable=False)


def pause_call(monkeypatch, owner: Any, name: str, *, after: bool = False, when=None) -> Pause:
    """Stop the next call of ``owner.name`` matching ``when`` before it runs, or ``after`` it returned.

    Only the first matching call stops; every other call runs straight through.
    """
    pause = Pause()
    original = getattr(owner, name)

    async def _paused(*args, **kwargs):
        stops = not pause.reached.is_set() and (when is None or when(*args, **kwargs))
        if stops and not after:
            await pause()
        result = await original(*args, **kwargs)
        if stops and after:
            await pause()
        return result

    monkeypatch.setattr(owner, name, _paused)
    return pause


class RecordingSaver:
    """A checkpoint saver that records every thread ``adelete_thread`` was asked to forget; it holds no checkpoint."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)

    async def alist(self, config: Any, *, limit: int | None = None) -> AsyncIterator[Any]:
        return
        yield


def answer_checkpoints_with(monkeypatch: pytest.MonkeyPatch, saver: object) -> None:
    """Answer the checkpoint provider with ``saver``, the model call's threads' store among its readers."""
    import tai42_kit.llm.checkpoint.checkpoint_registry as registry_mod
    import tai42_kit.llm.settings as settings_mod

    from tai42_skeleton.operations.model_call import thread_store as model_call_thread_store

    class _Registry:
        async def get_checkpointer(self, provider: str, conn_string: str | None, retention: object = None) -> object:
            return saver

    class _ProviderSettings:
        checkpoint = "memory"
        checkpoint_conn_string = None

    for module in (registry_mod, model_call_thread_store):
        monkeypatch.setattr(module, "checkpoint_registry", lambda: _Registry())
    for module in (settings_mod, model_call_thread_store):
        monkeypatch.setattr(module, "llm_provider_settings", lambda: _ProviderSettings())


@pytest.fixture
def model_call_savers(monkeypatch: pytest.MonkeyPatch) -> dict[str, RecordingSaver]:
    """The model call's threads' stores, each provider answered by its own :class:`RecordingSaver`; ``gone`` is
    registered by no one."""
    from tai42_kit.llm.checkpoint import UnknownCheckpointProviderError

    from tai42_skeleton.operations.model_call import thread_store

    savers: dict[str, RecordingSaver] = {}

    class _Registry:
        async def get_checkpointer(
            self, *, provider: str, conn_string: str | None = None, retention: object = None
        ) -> RecordingSaver:
            if provider == "gone":
                raise UnknownCheckpointProviderError("Unsupported checkpoint provider: 'gone'; known: kept, memory")
            return savers.setdefault(provider, RecordingSaver())

    monkeypatch.setattr(thread_store, "checkpoint_registry", _Registry)
    return savers


@pytest.fixture
def checkpoint_saver(monkeypatch) -> RecordingSaver:
    """The checkpoint provider answered by one :class:`RecordingSaver`."""
    saver = RecordingSaver()
    answer_checkpoints_with(monkeypatch, saver)
    return saver


@pytest.fixture
async def lua_env(monkeypatch) -> AsyncIterator[LuaEnv]:
    """Every conversations store and the real durable manager on ``fakeredis[lua]``, so each
    write runs the REAL script text: the records, persons, routing rows, modes, leases and the
    send-receipt index all share the one client."""
    from fakeredis import aioredis

    from tai42_skeleton.channels import send_receipts as send_receipts_module
    from tai42_skeleton.conversations.managers import redis_conversations_manager as manager_module

    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    caps_module._CAPS_CACHE.clear()
    client = aioredis.FakeRedis(decode_responses=True)

    _ctx = client_ctx_yielding(client)

    for module in (
        persons_module,
        ledger_module,
        mode_store_module,
        pair_codes_module,
        target_config_module,
        throttle_module,
        redis_lease_module,
        overlap_module,
        manager_module,
        send_receipts_module,
    ):
        monkeypatch.setattr(module, "client_ctx", _ctx)
    serve_record_store_client(monkeypatch, _ctx)
    manager = RedisConversationsManager(conversations_settings())
    # The process singleton itself, so every module that bound ``get_conversations_manager`` at
    # import answers this manager too.
    cache_module._CONVERSATIONS_MANAGER_CACHE[cache_module._CONVERSATIONS_MANAGER_KEY] = manager
    try:
        yield LuaEnv(redis=client, manager=manager)
    finally:
        cache_module._CONVERSATIONS_MANAGER_CACHE.clear()
        await client.aclose()


def serve_conversations_from_fake_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRecordRedis:
    """Serve every conversations store from one fresh fake record Redis, the turn's identity and
    authorization seams admitting; returns the fake."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    serve_record_store_client(monkeypatch, client_ctx_yielding(fake))
    monkeypatch.setattr(ledger_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(target_config_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(mode_store_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(redis_lease_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(persons_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(pair_codes_module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(throttle_module, "client_ctx", client_ctx_yielding(fake))
    # The overlap-cancel marker read/write shares the record redis (its own client_ctx seam).
    monkeypatch.setattr(overlap_module, "client_ctx", client_ctx_yielding(fake))
    # Stub the execution-identity authorization seam so the bridge is tested in isolation.
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)
    return fake


class _ServedManager:
    """The conversations manager served when an attribute is read, so a test may serve one after building a store."""

    def __getattr__(self, name: str) -> Any:
        return getattr(cache_module.get_conversations_manager(), name)


def served_manager() -> BaseConversationsManager:
    """The manager a store built by a test is given: each read of it answers from the one served then."""
    return cast(BaseConversationsManager, _ServedManager())


def _store() -> ConversationRecordStore:
    """The record store on default settings, its manager the one served at each read."""
    return ConversationRecordStore(ConversationsSettings(), served_manager())


def _mode_store() -> ConversationModeStore:
    """The mode store on default settings, its manager the one served at each read."""
    return ConversationModeStore(ConversationsSettings(), served_manager())


def _unfinished_conversation_tasks() -> list[asyncio.Task[Any]]:
    """The turn, delivery and manual-mode announcement tasks still running."""
    tasks = (
        *schedule_module._TURN_TASKS,
        *delivery_tasks_module._DELIVERY_TASKS,
        *manual_inbound_module._ANNOUNCEMENTS,
    )
    return [t for t in tasks if not t.done()]


async def announcements_ended() -> None:
    """Let the manual-mode announcements in flight end."""
    await poll_until(lambda: not manual_inbound_module._ANNOUNCEMENTS)


async def _quiet() -> bool:
    """Whether no turn, delivery or announcement task runs, read again after one yield.

    A task that finished spawns its successor from a done callback, which runs on the next turn of the loop.
    """
    if _unfinished_conversation_tasks():
        return False
    await asyncio.sleep(0)
    return not _unfinished_conversation_tasks()


async def _settle() -> None:
    """Let the spawned turn, delivery, grace and announcement tasks run to completion.

    Raises when a task is still running at ``WAIT_TIMEOUT_S``: the assertions that follow would
    otherwise read a turn that has not run yet.
    """
    if not await condition_holds_within_bound(_quiet):
        pending = _unfinished_conversation_tasks()
        raise AssertionError(
            f"{len(pending)} turn/delivery/announcement task(s) still running after {WAIT_TIMEOUT_S}s: "
            f"{[t.get_name() for t in pending]}"
        )


async def record_is(message_id: str, status: DeliveryStatus) -> bool:
    record = await _store().get_record(message_id)
    return record is not None and record.delivery_status is status


def _wire(
    monkeypatch,
    manager: FakeManager,
    channel: FakeChannel | None = None,
    *,
    template_by_id: dict[str, str] | None = None,
) -> None:
    serve_manager_to_turns_and_deliveries(monkeypatch, manager)
    # The turn renders a tool route's reply jq slot, and the door-contract helper renders the
    # start/cancel/resume/extras jq slots, through the bound resource manager immediately before
    # evaluating them; a fake renders inline slots verbatim and a stored id from ``template_by_id``.
    fake_template_app = _FakeTemplateApp(template_by_id)
    monkeypatch.setattr(route_reply_module, "tai42_app", fake_template_app)
    monkeypatch.setattr(door_contract_module, "tai42_app", fake_template_app)
    if channel is not None:
        # The reply's send and the turn's reply-window read resolve the SAME registered channel.
        serve_delivery_app(monkeypatch, _FakeApp(channel))
        monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))


def _accepting_callback(
    posted: list[Any] | None = None,
    *,
    record: Callable[[str, bytes, str], Any] = lambda url, body, signature: url,
):
    """A callback POST that the receiver accepts, appending ``record(url, body, signature)`` of each
    post (its URL by default) to ``posted`` when given."""

    async def _post(url, body, signature, timeout_seconds):
        if posted is not None:
            posted.append(record(url, body, signature))
        return 200

    return _post


def _completion_warnings(caplog, completion_id: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == _TURN_LOGGER and completion_id in record.getMessage()
    ]


class MemoryTool(DeclaresNoRunKind):
    """A tool registry whose tool accumulates the messages it has seen per thread and answers with the running
    history — so a second turn on the same thread proves the turn ran under the SAME thread (its door context's)."""

    def __init__(self) -> None:
        self.threads: dict[str, list[str]] = {}

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        context = current_state_context()
        history = self.threads.setdefault(context.thread if context is not None and context.thread else "", [])
        history.append(arguments["message"])
        return " | ".join(history)


async def _all_record_ids(store: ConversationRecordStore) -> list[str]:
    return sorted(r.message_id for r in (await store.list_by_status(frozenset(DeliveryStatus))).items)


# The channel-door tool payload with no params — the byte-identical baseline every
# ``None``/empty-params turn must reproduce exactly (``start_expr="."`` passes it whole).
_BASELINE_CHANNEL_PAYLOAD = {
    "message": "hi",
    "sender": "+15550002222",
    "our_identity": "+15550001111",
    "channel": "twilio",
    "route": "tool-line",
    "thread_id": "bridge:tool-line:+15550002222",
}


class BlockingTool(DeclaresNoRunKind):
    """A tool registry whose tool holds its turn open until released, so a second message for the same
    thread meets a genuinely full per-thread FIFO."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        text = arguments["message"]
        self.calls.append(text)
        self.entered.set()
        await park_until(self.release)
        return f"echo: {text}"


def _intake_record(message_id: str, provider_message_id: str):
    """An ``accepted`` record with no outcome — what a worker leaves behind when it stops
    between accepting a message and finishing its turn."""
    from tai42_skeleton.conversations.models import ConversationRecord

    now = time.time()
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel:twilio",
        thread_id="bridge:line:+15550002222",
        client_address="+15550002222",
        our_identity="+15550001111",
        provider_message_id=provider_message_id,
        origin="client",
        inbound_text=f"ask {message_id}",
        delivery_status=DeliveryStatus.ACCEPTED,
        created_at=now,
        updated_at=now,
    )


async def _create_stranded_intake(store: ConversationRecordStore, fake: FakeRecordRedis, message_id: str) -> None:
    """Persist an intake record whose intake lease has LAPSED — what a worker that died
    mid-turn leaves behind, and the only shape the re-drive may adopt."""
    await create_record(store, _intake_record(message_id, "PID1"), intake_token="dead-worker")
    await lapse_intake_lease(fake, message_id)


async def lapse_intake_lease(fake: FakeRecordRedis, message_id: str) -> None:
    """Leave the record at intake under a dead worker's lease that has already lapsed."""
    key = ConversationsSettings().keyspace.record_key(message_id)
    fields = await fake.hgetall(key)
    fake.seed_hash(key, fields | {"intake_claim": f"dead-worker:{time.time() - 1}"})


async def _intake_lease(fake: FakeRecordRedis, message_id: str) -> str:
    return (await fake.hgetall(ConversationsSettings().keyspace.record_key(message_id)))["intake_claim"]


async def _intake_lease_expiry(fake: FakeRecordRedis, message_id: str) -> float:
    """The epoch second at which ``message_id``'s intake lease lapses."""
    return float((await _intake_lease(fake, message_id)).rpartition(":")[2])


# The door rules the route-create union carries, one refused body per rule: (body overrides,
# the violated rule its refusal names) — refused alike at the HTTP extractor and at the operation.
DOOR_RULE_REFUSALS = [
    ({"door": "api:conversations-messages", "our_identity": "+15550001111"}, "Input should be None"),
    (
        {"door": "api:conversations-messages", "callback_url": "https://user@cb.example/x"},
        "String should match pattern",
    ),
    ({"door": "api:conversations-messages", "callback_url": "http://cb.example/x"}, "String should match pattern"),
    ({"door": "channel:twi:lio", "our_identity": "+15550001111"}, CONVERSATION_DOOR_RULE),
    (
        {"door": "channel:twilio", "our_identity": "+1", "callback_url": "https://cb.example/x"},
        "Input should be None",
    ),
    ({"door": "email"}, CONVERSATION_DOOR_RULE),
]


class _UntouchedManager:
    """A conversations manager that notes each use in ``uses`` and fails it."""

    def __init__(self, uses: list[str]) -> None:
        self._uses = uses

    def __getattr__(self, name: str):
        self._uses.append(name)
        raise AssertionError(f"the conversations manager was used ({name}) with no conversations store")


@pytest.fixture
def no_store(monkeypatch) -> Iterator[list[str]]:
    """No conversations store configured. Yields the list of uses of the manager singleton or the
    record store, each of which also fails where it happens, so a door that still reaches for
    either is caught even where its caller swallows the failure."""
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    assert conversations_settings().in_memory
    uses: list[str] = []

    def _refused(self, *args, **kwargs):
        uses.append("ConversationRecordStore")
        raise AssertionError("a ConversationRecordStore was built with no conversations store")

    monkeypatch.setattr(records_module.ConversationRecordStore, "__init__", _refused)
    cache_module._CONVERSATIONS_MANAGER_CACHE[cache_module._CONVERSATIONS_MANAGER_KEY] = _UntouchedManager(uses)
    yield uses
    cache_module._CONVERSATIONS_MANAGER_CACHE.clear()
