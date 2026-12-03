"""Fakes for the redis-backed conversation routing-row store.

``FakeRedis`` covers the STRING + SET operations the manager calls plus the two atomic
put/delete ``eval`` scripts. Single-threaded async, so each script runs atomically.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel
from tai42_contract.agent import Agent
from tai42_contract.channels import ChannelDeliveryError, ReplyWindow
from tai42_contract.conversations import (
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationRoute,
    Person,
    PersonAddress,
    ReplyTexts,
    conversation_door_kind,
)
from tai42_contract.interactions.models import MediaKind
from tai42_contract.template import TemplatedText
from tai42_kit.utils import render as door_contract_module
from tests._helpers import AddressingChannel
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.app.conversations_facet import ConversationsFacet
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import mode as mode_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations import thread_lease as thread_lease_module
from tai42_skeleton.conversations.managers.base_conversations_manager import (
    BaseConversationsManager,
    DoorFlipRefusedError,
)
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, SentMessage
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings, conversations_settings
from tai42_skeleton.conversations.target_validators import TargetBindValidatorRegistry
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import schedule as schedule_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module
from tai42_skeleton.operations import conversations as ops

from .._fakes.access_control_gate import set_access_control
from .._fakes.ownership_check import admit_every_use
from .._fakes.recording_storage import MappedStorage
from .._fakes.stored_file_ownership import HeldStoredFiles, install_stored_file_ownership
from .fake_record_redis import FakeRecordRedis, make_record_client_ctx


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


def make_client_ctx(fake: object):
    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield fake

    return _ctx


# -- routing-operation test doubles + the standard happy-path environment ---------------------
#
# Shared by the route-CRUD and thread/person-delete operation suites: a dict-backed manager that
# admits ``_require_backend``, the agent/tool registries the create door checks a target against,
# and the ``wired`` fixture that binds them alongside a pass-role key bind.


class _DictManager(BaseConversationsManager):
    """A dict-backed routing-row store standing in for the redis manager (it is NOT the
    in-memory 501 manager, so ``_require_backend`` admits it).

    It mirrors each row into the record store's redis, where the real manager keeps it:
    the record create reads the routing row there to decide whether the route still routes,
    and the real ``put_route`` refuses a door-kind flip of a route holding threads in the same step
    as the write, so this stand-in owes the same refusal."""

    @property
    def durable(self) -> bool:
        return True

    def __init__(self, redis: FakeRecordRedis) -> None:
        super().__init__(ConversationsSettings())
        self.rows: dict[str, ConversationRoute] = {}
        self._redis = redis

    async def rewrite_route(self, route: ConversationRoute) -> bool:
        if route.route_name not in self.rows:
            return False
        self.rows[route.route_name] = route
        return True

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

    async def get_route(self, route_name: str) -> ConversationRoute | None:
        return self.rows.get(route_name)

    async def delete_route(self, route_name: str) -> bool:
        self._redis.drop_route(route_name)
        return self.rows.pop(route_name, None) is not None

    async def list_routes(self) -> tuple[dict[str, ConversationRoute], int]:
        return dict(self.rows), 0


def serve_stores[M: BaseConversationsManager](manager: M, **stores: object) -> M:
    """Have ``manager``'s named store accessors serve the given doubles; an unknown accessor name is refused."""
    for name, store in stores.items():
        if not isinstance(getattr(type(manager), name, None), cached_property):
            raise AttributeError(f"{type(manager).__name__} has no store accessor {name!r}")
        setattr(manager, name, store)
    return manager


def fixed_settings(settings: ConversationsSettings) -> Callable[[], ConversationsSettings]:
    """A settings source that always returns ``settings``, for a caps or lease built outside the singleton."""
    return lambda: settings


def durable_manager(**stores: object) -> RedisConversationsManager:
    """The real durable manager over the current settings, its named store accessors served by ``stores``."""
    manager = RedisConversationsManager(conversations_settings())
    serve_stores(manager, **stores)
    return manager


class _AgentInput(BaseModel):
    user_message: str = ""


class _MemoryAgent(MemorylessTestAgent):
    """An agent that holds thread memory — implements ``append_thread_messages``, so it can
    serve manual mode."""

    tool_name = "memory"
    ToolInput = _AgentInput

    async def run(self, *, user_message: TemplatedText | None = None, **kwargs):
        return ""

    async def append_thread_messages(self, *, thread_id, messages, **kwargs) -> None:
        return None


class _MemorylessAgent(MemorylessTestAgent):
    """An agent that leaves ``append_thread_messages`` the ABC default, so it cannot serve
    manual mode."""

    tool_name = "memoryless"
    ToolInput = _AgentInput

    async def run(self, *, user_message: TemplatedText | None = None, **kwargs):
        return ""


class _AskingAgent(MemorylessTestAgent):
    """An agent whose declared ``tool_names`` include ``ask``, so it can ask its caller mid-run
    and the platform bind validator requires the route's reply/resume path."""

    tool_name = "asker"
    tool_names: ClassVar[list[str]] = ["ask"]
    ToolInput = _AgentInput

    async def run(self, *, user_message: TemplatedText | None = None, **kwargs):
        return ""

    async def append_thread_messages(self, *, thread_id, messages, **kwargs) -> None:
        return None


class _FakeAgents:
    def __init__(self, agents: dict[str, Agent]) -> None:
        self._agents = agents

    def all_agents(self) -> dict[str, Agent]:
        return dict(self._agents)


def _plain_tool(name: str) -> Any:
    """A FunctionTool named ``name`` — a base (non-preset) tool for the fake registry."""
    from fastmcp.tools import Tool

    return Tool.from_function(lambda x: x, name=name)


def _preset_tool(base: Any, name: str) -> Any:
    """A TransformedTool named ``name`` over ``base`` — a preset for the fake registry.

    Walks ``parent_tool`` back to ``base`` exactly as a live preset does, so the bind check's
    owner resolution reaches the base tool (or agent run tool) a preset is built on.
    """
    from fastmcp.tools import Tool

    return Tool.from_tool(base, name=name)


class _OpsFakeTools:
    def __init__(self, tools: dict[str, Any]) -> None:
        self._tools = tools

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
        # No tool in this registry carries extension branches.
        return []

    def delete_referees(self) -> list[Any]:
        # No delete veto is registered.
        return []


class _FakeResourceManager:
    """Renders a route jq slot: inline ``content`` verbatim, or a stored ``id`` from a
    per-id map — an unmapped id is the loud not-found the real manager raises."""

    def __init__(self, by_id: dict[str, str] | None = None) -> None:
        self._by_id = by_id or {}

    async def render_templated_text(self, text, locale=None):
        if text.id is not None:
            from tai42_contract.template import TemplateNotFoundError

            if text.id not in self._by_id:
                raise TemplateNotFoundError(
                    f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
                )
            return self._by_id[text.id]
        assert text.content is not None
        return text.content


class _FakeStorage:
    def __init__(self, resource_manager: _FakeResourceManager, provider: MappedStorage) -> None:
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


class _OpsFakeApp:
    def __init__(self, agents: dict[str, Agent], tools: dict[str, Any], by_id: dict[str, str] | None = None) -> None:
        from tai42_skeleton.app.facets import StatesFacet
        from tai42_skeleton.states.service import StatesService

        self.agents = _FakeAgents(agents)
        self.tools = _OpsFakeTools(tools)
        self.channels = _FakeChannels(FakeChannel())
        self.presets = _OpsFakePresets()
        self._target_validator_registry = TargetBindValidatorRegistry()
        self.conversations = ConversationsFacet(self)  # pyright: ignore[reportArgumentType]
        # The provider holds what the resource manager serves, so the stored-id check finds it.
        self.storage = _FakeStorage(_FakeResourceManager(by_id), MappedStorage(dict(by_id or {})))
        # The ``app.states`` seam the widened thread/person delete ops reach to forget a
        # forgotten subject's declared state. Inert while the states feature is unconfigured
        # (the delete's state-erase step no-ops then); a test that wires the fake state store
        # drives it through this real service.
        self._states_service = StatesService()
        self.states = StatesFacet(self)  # pyright: ignore[reportArgumentType]

    def target_validator(self, target_kind, target_name):
        return self._target_validator_registry.get(target_kind, target_name)


@pytest.fixture
def record_redis(monkeypatch) -> FakeRecordRedis:
    """The answer/record store's redis, behind the ops that reach the thread indexes and the person rows."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    fake = FakeRecordRedis()
    ctx = make_record_client_ctx(fake)
    monkeypatch.setattr(records_module, "client_ctx", ctx)
    monkeypatch.setattr(thread_lease_module, "client_ctx", ctx)
    monkeypatch.setattr(persons_module, "client_ctx", ctx)
    return fake


@pytest.fixture
def wired(monkeypatch, record_redis):
    """Wire a dict-backed manager, a pass-role bind that returns a fingerprint, an agent
    registry holding ``relay`` and a tool registry holding ``echo-tool`` — the standard
    happy-path environment."""
    manager = _DictManager(record_redis)
    monkeypatch.setattr(ops, "get_conversations_manager", lambda: manager)

    async def _bindable(caller, kind, runs_as, *, owner):
        return "fp-derived"

    async def _caller():
        return object()

    monkeypatch.setattr(ops, "assert_runs_as_bindable", _bindable)
    monkeypatch.setattr(ops, "resolve_caller", _caller)
    # The deployment's own principal owns every route these tests write: access control off for the ownership rule.
    set_access_control(monkeypatch, enable=False)

    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance

    # A tool registry of base tools, the per-agent run tools (so a ``tool``-kind route can target an
    # agent, which every agent also is), and presets over both a plain tool and the asking agent (so
    # the bind check's owner resolution walks the ``parent_tool`` chain to the base).
    echo_tool = _plain_tool("echo-tool")
    agent_run_tools = {name: _plain_tool(name) for name in ("relay", "mute", "asker")}
    tools = {
        "echo-tool": echo_tool,
        "other-tool": _plain_tool("other-tool"),
        "echo-preset": _preset_tool(echo_tool, "echo-preset"),
        "asker-preset": _preset_tool(agent_run_tools["asker"], "asker-preset"),
        **agent_run_tools,
    }
    app = _OpsFakeApp(
        {"relay": _MemoryAgent(), "mute": _MemorylessAgent(), "asker": _AskingAgent()},
        tools,
        by_id={"route-payload": "{message: .message}", "route-reply": ".result.reply // null"},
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

    monkeypatch.setenv("INTERACTIONS_REDIS_URL", "redis://localhost:6379/0")
    fake = InteractionsFakeRedis()

    @asynccontextmanager
    async def _ctx(client_cls, settings=None, *, fresh=False, **kwargs):
        yield fake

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


class _EchoInput(BaseModel):
    user_message: str = ""


class EchoAgent(MemorylessTestAgent):
    tool_name = "echo"
    ToolInput = _EchoInput

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.calls.append((text, thread_id))
        return f"echo: {text}"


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


class _FakeTemplateResourceManager:
    """Renders a route jq slot: inline ``content`` verbatim, or a stored ``id`` from a
    per-id map — an unmapped id is the loud not-found the real manager raises."""

    def __init__(self, by_id: dict[str, str] | None = None) -> None:
        self._by_id = by_id or {}

    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        if text.id is not None:
            from tai42_contract.template import TemplateNotFoundError

            if text.id not in self._by_id:
                raise TemplateNotFoundError(
                    f"references stored id {text.id!r}, which could not be fetched: Template {text.id!r} not found."
                )
            return self._by_id[text.id]
        assert text.content is not None
        return text.content


class _FakeTemplateStorage:
    def __init__(self, resource_manager: _FakeTemplateResourceManager) -> None:
        self.resource_manager = resource_manager


class _FakeTemplateApp:
    def __init__(self, by_id: dict[str, str] | None = None) -> None:
        self.storage = _FakeTemplateStorage(_FakeTemplateResourceManager(by_id))


def _channel_route(
    route_name: str = "line",
    our_identity: str = "+15550001111",
    *,
    turns_per_hour_override: int | None = None,
    reply_texts: ReplyTexts | None = None,
) -> ConversationRoute:
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door="channel:twilio",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
        turns_per_hour_override=turns_per_hour_override,
        reply_texts=reply_texts,
    )


def _api_route(
    route_name: str = "chat",
    *,
    turns_per_hour_override: int | None = None,
    reply_texts: ReplyTexts | None = None,
) -> ConversationRoute:
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
        turns_per_hour_override=turns_per_hour_override,
        reply_texts=reply_texts,
    )


def _api_route_no_callback(route_name: str = "chat") -> ConversationRoute:
    """A poll-only api route: no callback declared, so it carries no signing secret and its
    answer is read back from the poll door."""
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        callback_url=None,
        callback_secret=None,
        runs_as_fingerprint="fp-1",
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
    monkeypatch.setattr(media_meta_module, "client_ctx", make_client_ctx(client))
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
    )


def _tool_api_route(
    route_name: str = "tool-api",
    *,
    target_name: str = "echo-tool",
    start_expr: str | None = None,
    reply_expr: str | None = None,
    reply_texts: ReplyTexts | None = None,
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
    )


class _FakeTools:
    """A tool registry whose ``run_tool`` returns whatever a supplied callable produces from
    the dispatched kwargs — the stateless dispatch the tool-target turn drives."""

    def __init__(self, fn) -> None:
        self.fn = fn
        self.calls: list[dict] = []
        # The extras mapping each dispatch carried, in call order (a door's ``extras_expr`` result).
        self.extras: list = []

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None):
        self.calls.append({"key": key, "arguments": arguments, "offload_sync": offload_sync})
        self.extras.append(extras)
        return self.fn(arguments)


def _wire_tool(monkeypatch, fn) -> _FakeTools:
    tools = _FakeTools(fn)
    monkeypatch.setattr(accessors_module, "_tools", lambda: tools)
    return tools


@asynccontextmanager
async def _fake_bind(runs_as, *, bound_fingerprint, door, owner=None):
    yield CallerIdentity(user_id=runs_as)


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
        await self.release.wait()
        return await super().notify(notification)


class RaisingGatedChannel(GatedChannel):
    """A gated channel whose released send is refused by the medium."""

    async def notify(self, notification):
        self.entered.set()
        await self.release.wait()
        raise ChannelDeliveryError("the medium refused the send", retryable=False)


class Pause:
    """A point an awaited call stops at: ``reached`` is set there and the call waits on ``go``."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def hold(self) -> None:
        self.reached.set()
        await self.go.wait()


def pause_call(monkeypatch, owner: Any, name: str, *, after: bool = False, when=None) -> Pause:
    """Stop the next call of ``owner.name`` matching ``when`` before it runs, or ``after`` it returned.

    Only the first matching call stops; every other call runs straight through.
    """
    pause = Pause()
    original = getattr(owner, name)

    async def _paused(*args, **kwargs):
        stops = not pause.reached.is_set() and (when is None or when(*args, **kwargs))
        if stops and not after:
            await pause.hold()
        result = await original(*args, **kwargs)
        if stops and after:
            await pause.hold()
        return result

    monkeypatch.setattr(owner, name, _paused)
    return pause


class RecordingSaver:
    """A checkpoint saver that records every thread ``adelete_thread`` was asked to forget."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


@pytest.fixture
def checkpoint_saver(monkeypatch) -> RecordingSaver:
    """The checkpoint provider answered by one :class:`RecordingSaver`."""
    import tai42_kit.llm.checkpoint.checkpoint_registry as registry_mod
    import tai42_kit.llm.settings as settings_mod

    class _Registry:
        async def get_checkpointer(self, provider: str, conn_string: str | None) -> RecordingSaver:
            return saver

    class _ProviderSettings:
        checkpoint = "memory"
        checkpoint_conn_string = None

    saver = RecordingSaver()
    monkeypatch.setattr(registry_mod, "checkpoint_registry", lambda: _Registry())
    monkeypatch.setattr(settings_mod, "llm_provider_settings", lambda: _ProviderSettings())
    return saver


@pytest.fixture
async def lua_env(monkeypatch) -> AsyncIterator[LuaEnv]:
    """Every conversations store and the real durable manager on ``fakeredis[lua]``, so each
    write runs the REAL script text: the records, persons, routing rows, modes, leases and the
    send-receipt index all share the one client."""
    from fakeredis import aioredis

    from tai42_skeleton.channels import send_receipts as send_receipts_module
    from tai42_skeleton.conversations import pair_codes as pair_codes_module
    from tai42_skeleton.conversations import redeem_throttle as throttle_module
    from tai42_skeleton.conversations.managers import redis_conversations_manager as manager_module

    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    caps_module._CAPS_CACHE.clear()
    client = aioredis.FakeRedis(decode_responses=True)

    @asynccontextmanager
    async def _ctx(client_cls, settings=None, **kwargs):
        yield client

    for module in (
        records_module,
        persons_module,
        ledger_module,
        mode_module,
        pair_codes_module,
        target_config_module,
        throttle_module,
        thread_lease_module,
        overlap_module,
        manager_module,
        send_receipts_module,
    ):
        monkeypatch.setattr(module, "client_ctx", _ctx)
    manager = RedisConversationsManager(conversations_settings())
    # The process singleton itself, so every module that bound ``get_conversations_manager`` at
    # import answers this manager too.
    cache_module._CONVERSATIONS_MANAGER_CACHE[cache_module._CONVERSATIONS_MANAGER_KEY] = manager
    try:
        yield LuaEnv(redis=client, manager=manager)
    finally:
        cache_module._CONVERSATIONS_MANAGER_CACHE.clear()
        await client.aclose()


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    monkeypatch.setattr(records_module, "client_ctx", make_record_client_ctx(fake))
    monkeypatch.setattr(ledger_module, "client_ctx", make_record_client_ctx(fake))
    monkeypatch.setattr(target_config_module, "client_ctx", make_record_client_ctx(fake))
    monkeypatch.setattr(mode_module, "client_ctx", make_record_client_ctx(fake))
    monkeypatch.setattr(thread_lease_module, "client_ctx", make_record_client_ctx(fake))
    monkeypatch.setattr(persons_module, "client_ctx", make_record_client_ctx(fake))
    # The overlap-cancel marker read/write shares the record redis (its own client_ctx seam).
    monkeypatch.setattr(overlap_module, "client_ctx", make_record_client_ctx(fake))
    # Stub the execution-identity authorization seam so the bridge is tested in isolation.
    # ``bind_execution_identity`` is read at call time by both the agent and tool turn modules.
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)

    async def _allow(identity, agent_name, **kwargs):
        return None

    monkeypatch.setattr(agent_turn_module, "authorize_execution_agent_run", _allow)
    return fake


def _store() -> ConversationRecordStore:
    return ConversationRecordStore(ConversationsSettings())


# How long ``_settle`` waits for the spawned tasks: the default settles measured up to 1.1 s
# with the package run alone under heavy host load, and a whole parallel suite runs slower.
# A settle returns as soon as the tasks are done, so the bound costs a passing test nothing.
SETTLE_TIMEOUT_S = 10.0


async def _settle(timeout: float = SETTLE_TIMEOUT_S) -> None:
    """Let the spawned turn, delivery and grace tasks run to completion.

    Raises when a task is still running at ``timeout``: the assertions that follow would
    otherwise read a turn that has not run yet.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tasks = [t for t in (*schedule_module._TURN_TASKS, *delivery_module._DELIVERY_TASKS) if not t.done()]
        if not tasks:
            await asyncio.sleep(0)
            # Recompute after the yield: a task can appear between the two checks, so wait on
            # the fresh list (asyncio.wait raises on an empty set), and return only when it
            # is still empty.
            tasks = [t for t in (*schedule_module._TURN_TASKS, *delivery_module._DELIVERY_TASKS) if not t.done()]
            if not tasks:
                return
        await asyncio.wait(tasks, timeout=0.05)
    pending = [t for t in (*schedule_module._TURN_TASKS, *delivery_module._DELIVERY_TASKS) if not t.done()]
    if pending:
        raise AssertionError(
            f"{len(pending)} turn/delivery task(s) still running after {timeout}s: {[t.get_name() for t in pending]}"
        )


def _wire(
    monkeypatch,
    manager: FakeManager,
    channel: FakeChannel | None = None,
    *,
    template_by_id: dict[str, str] | None = None,
) -> None:
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: manager)
    # Every turn submodule reads the conversations manager through the cache module, and
    # ``mode.default_mode`` resolves a person thread's spanned routes through the same lazy
    # accessor, so the fake manager answers everywhere through this one patch point.
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    # The turn renders a tool route's reply jq slot, and the door-contract helper renders the
    # start/cancel/resume/extras jq slots, through the bound resource manager immediately before
    # evaluating them; a fake renders inline slots verbatim and a stored id from ``template_by_id``.
    fake_template_app = _FakeTemplateApp(template_by_id)
    monkeypatch.setattr(tool_turn_module, "tai42_app", fake_template_app)
    monkeypatch.setattr(door_contract_module, "tai42_app", fake_template_app)
    if channel is not None:
        # The reply's send and the turn's reply-window read resolve the SAME registered channel.
        monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))
        monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))


def _accepting_callback():
    async def _post(url, body, signature, timeout_seconds):
        return 200

    return _post


def _completion_warnings(caplog, completion_id: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name == _TURN_LOGGER and completion_id in record.getMessage()
    ]


class MemoryAgent(MemorylessTestAgent):
    """An agent that accumulates the messages it has seen per ``thread_id`` and answers
    with the running history — so a second turn on the same thread proves the bridge
    handed it the SAME ``thread_id`` (the memory key)."""

    tool_name = "memo"
    ToolInput = _EchoInput

    def __init__(self) -> None:
        self.threads: dict[str, list[str]] = {}

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        history = self.threads.setdefault(thread_id or "", [])
        history.append(text)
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


class BlockingAgent(MemorylessTestAgent):
    """An agent that holds its turn open until released, so a second message for the same
    thread meets a genuinely full per-thread FIFO."""

    tool_name = "block"
    ToolInput = _EchoInput

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.calls.append(text)
        self.entered.set()
        await self.release.wait()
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
    key = ConversationsSettings().keyspace.record_key(message_id)
    fields = await fake.hgetall(key)
    fake.seed_hash(key, fields | {"intake_claim": f"dead-worker:{time.time() - 1}"})


async def _intake_lease(fake: FakeRecordRedis, message_id: str) -> str:
    return (await fake.hgetall(ConversationsSettings().keyspace.record_key(message_id)))["intake_claim"]


# The door rules the route-create union carries, one refused body per rule: (body overrides,
# the failing location) — refused alike at the HTTP extractor and at the operation.
DOOR_RULE_REFUSALS = [
    ({"door": "api:conversations-messages", "our_identity": "+15550001111"}, "api.our_identity"),
    ({"door": "api:conversations-messages", "callback_url": "https://user@cb.example/x"}, "api.callback_url"),
    ({"door": "api:conversations-messages", "callback_url": "http://cb.example/x"}, "api.callback_url"),
    (
        {
            "door": "channel:twilio",
        },
        "channel.our_identity",
    ),
    ({"door": "channel:twi:lio", "our_identity": "+15550001111"}, "door"),
    (
        {"door": "channel:twilio", "our_identity": "+1", "callback_url": "https://cb.example/x"},
        "channel.callback_url",
    ),
    ({"door": "email"}, "door"),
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
