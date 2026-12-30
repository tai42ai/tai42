"""The preset DELETE gate's vetoes and cascades, driven at the operations layer.

A registered delete referee whose answer for a removed name is non-empty BLOCKS the delete
with a 409 that NAMES the holder (nothing is torn down, no cascade runs); an empty answer lets
the delete proceed; a referee that RAISES fails the delete loudly and the preset survives. A
delete removes the preset and every extension branch tool bound off it, so every veto, every
cascade and the overlay cleanup cover each of those names. The platform's own holders — a
hook, a schedule, the arguments either calls its tool with, an agent, a sub-MCP app, a conversation
route, a conversation config, a parked interaction, state records, a deferred call, a
tool-extensions entry, a setting, another stored preset composing a removed name — refuse the delete and show in
its preview. Generic fixtures only (echo).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord
from tai42_contract.presets import PresetBody
from tai42_contract.tools import ReferenceHolder
from tai42_contract.versioning.errors import DocumentNotFoundError
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.conversations as conversations_pkg
from tai42_skeleton.app import instance
from tai42_skeleton.conversations import cache as conversations_cache
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.errors import OperationFailedError
from tai42_skeleton.tools import holder_kinds

from .._fakes.caller_reach import bound_caller
from .._fakes.mcp_surface import presets_and_tools_removed_after
from .._fakes.owned_records import FixtureRecord, registered_records
from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS, store_preset_body
from .._fakes.stored_settings import serve_stored_settings
from .._fakes.templated_setting import HANDLER_ENV, prompted_settings_registered
from .._interactions_store import configure_interactions_store
from .._textless_errors import textless_errors

pytestmark = [
    pytest.mark.usefixtures(presets_and_tools_removed_after.__name__),
    pytest.mark.usefixtures("ownership_gate_off"),
]


_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["weather", "echo", "plan_tool"]}],
}


def _manifest() -> Manifest:
    return Manifest.model_validate(_MANIFEST)


@pytest.fixture(autouse=True)
def _isolate_referee_registry():
    yield
    instance.app._delete_referee_registry.reset()
    instance.app._delete_cascade_registry.reset()


async def _create(name: str, base_tool: str = "echo", **over: Any) -> None:
    await preset_ops.create_preset(
        name=name,
        base_tool=base_tool,
        description=over.get("description", "d"),
        fixed_kwargs=over.get("fixed_kwargs", {}),
        extensions=over.get("extensions", []),
        output_schema=over.get("output_schema"),
    )


_ITEM_HOLDER = ReferenceHolder(kind="fixture holder", tag="tools", name="n1", summary="item 'n1' binding references it")


async def _blocks(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {name: [_ITEM_HOLDER] for name in names}


async def _allows(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {}


async def _boom(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    raise RuntimeError("referee store unreadable")


async def _store_and_rehydrate(name: str, base_tool: str) -> None:
    """A stored preset over ``base_tool``, rehydrated into quarantine: ``name`` a live tool, or the base absent."""
    body = PresetBody(base_tool=base_tool, description="d", fixed_kwargs={}, extensions=[])
    await instance.app.versioning.store.create("preset", name, body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS)
    await instance.app.preset_manager.rehydrate()
    assert instance.app.preset_manager.is_quarantined(name)


class _Route:
    def __init__(self, route_name: str, target_name: str) -> None:
        self.route_name = route_name
        self.target_kind = "tool"
        self.target_name = target_name


class _RoutesManager:
    durable = False
    target_configs: Any = None

    def __init__(self, *routes: _Route) -> None:
        self._routes = {route.route_name: route for route in routes}

    async def list_routes(self) -> tuple[dict[str, _Route], None]:
        return dict(self._routes), None


def _bind_routes(monkeypatch, *routes: _Route) -> None:
    manager = _RoutesManager(*routes)
    monkeypatch.setattr(conversations_pkg, "get_conversations_manager", lambda: manager)


def test_facet_registers_lists_and_rejects_duplicate(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._delete_referee_registry.reset()
            instance.app.tools.register_delete_referee(_allows)
            assert instance.app.tools.delete_referees() == [_allows]
            with pytest.raises(ValueError, match="already registered"):
                instance.app.tools.register_delete_referee(_allows)

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_vetoing_referee_blocks_the_delete_and_names_the_holder(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._delete_referee_registry.reset()
            await _create("p")
            instance.app.tools.register_delete_referee(_blocks)
            with pytest.raises(ConflictError, match="item 'n1' binding references it"):
                await preset_ops.delete_preset("p")
            # Nothing was torn down — the preset is still registered.
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


def test_an_allowing_referee_lets_the_delete_proceed(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._delete_referee_registry.reset()
            await _create("p")
            instance.app.tools.register_delete_referee(_allows)
            result = await preset_ops.delete_preset("p")
            assert result["deleted"] is True
            assert not instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


def test_a_raising_referee_fails_the_delete_loudly(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            instance.app._delete_referee_registry.reset()
            await _create("p")
            instance.app.tools.register_delete_referee(_boom)
            with pytest.raises(RuntimeError, match="referee store unreadable"):
                await preset_ops.delete_preset("p")
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_the_refusal_lists_each_holder_and_carries_them(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_referee(_blocks)
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("p")
            assert caught.value.message == (
                "preset 'p' cannot be deleted — held by:\n"
                "- item 'n1' binding references it\n"
                "remove those references first"
            )
            assert caught.value.extra == {"holders": [_ITEM_HOLDER.model_dump()]}

    asyncio.run(run())


def test_a_role_member_refused_delete_counts_the_holders_its_role_cannot_read(versioning_pg, monkeypatch) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_referee(_blocks)
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("p")
            assert caught.value.message == (
                "preset 'p' cannot be deleted — held by:\n"
                "- fixture holder: 1 not readable with your role\n"
                "ask someone with access to 'tools' to remove those references first"
            )
            assert caught.value.extra == {
                "holders": [
                    {
                        "kind": "fixture holder",
                        "tag": "tools",
                        "name": "tools",
                        "locator": {"count": 1},
                        "summary": "fixture holder: 1 not readable with your role",
                        "owned_kind": None,
                    }
                ]
            }
            assert instance.app.preset_manager.is_registered("p")

    with bound_caller(monkeypatch, {"presets": "write"}):
        asyncio.run(run())


def test_a_referee_answering_anything_but_holders_fails_the_delete_naming_it(versioning_pg) -> None:
    async def _strings(names: frozenset[str]) -> dict[str, list[str]]:
        return {name: ["a plain line"] for name in names}

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_referee(_strings)  # type: ignore[arg-type]
            with pytest.raises(TypeError, match="_strings"):
                await preset_ops.delete_preset("p")
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_refused_delete_runs_no_cleanup(versioning_pg, monkeypatch) -> None:
    cleaned: list[str] = []

    async def _cleanup(name: str) -> None:
        cleaned.append(name)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_cascade(_cleanup)
            _bind_routes(monkeypatch, _Route("r1", "p"))
            registered_records(monkeypatch, {"routes": {"r1": FixtureRecord(owner="deployment")}})
            with pytest.raises(ConflictError, match="conversation route 'r1'"):
                await preset_ops.delete_preset("p")
            assert cleaned == []
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


def test_an_allowed_delete_runs_each_cascade_once_before_the_record_is_removed(versioning_pg) -> None:
    seen: list[tuple[str, bool]] = []

    async def _cleanup(name: str) -> None:
        stored = {record.name for record in await instance.app.presets.store.list_presets()}
        seen.append((name, name in stored))

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_cascade(_cleanup)
            assert (await preset_ops.delete_preset("p"))["deleted"] is True
            assert seen == [("p", True)]

    asyncio.run(run())


def test_a_raising_cascade_fails_the_delete_and_keeps_the_preset(versioning_pg) -> None:
    async def _cleanup_boom(_name: str) -> None:
        raise RuntimeError("cleanup store unreadable")

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_cascade(_cleanup_boom)
            with pytest.raises(OperationFailedError) as failed:
                await preset_ops.delete_preset("p")
            assert failed.value.message == (
                "preset 'p' cannot be deleted — a delete cascade failed for 'p': cleanup store unreadable"
            )
            assert isinstance(failed.value.__cause__, RuntimeError)
            assert instance.app.preset_manager.is_registered("p")
            assert (await instance.app.presets.store.get_preset("p")).name == "p"

    asyncio.run(run())


@textless_errors
def test_a_cascade_that_raises_with_no_text_is_told_by_its_type(versioning_pg, error: Exception) -> None:
    async def _cleanup_raises(_name: str) -> None:
        raise error

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_cascade(_cleanup_raises)
            with pytest.raises(OperationFailedError) as failed:
                await preset_ops.delete_preset("p")
            assert failed.value.message == (
                f"preset 'p' cannot be deleted — a delete cascade failed for 'p': {type(error).__name__}"
            )

    asyncio.run(run())


def test_a_cascade_refusing_with_a_typed_error_fails_the_delete_with_that_error(versioning_pg) -> None:
    refusal = ConflictError("the cascade's own refusal")

    async def _cleanup_refusing(_name: str) -> None:
        raise refusal

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            instance.app.tools.register_delete_cascade(_cleanup_refusing)
            with pytest.raises(ConflictError) as refused:
                await preset_ops.delete_preset("p")
            assert refused.value is refusal
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_veto_holding_a_branch_of_the_preset_blocks_the_delete(versioning_pg) -> None:
    asked: list[frozenset[str]] = []
    branch_holder = ReferenceHolder(
        kind="fixture holder", tag="tools", name="relay", summary="fixture holder 'relay' names 'alerts_exta'"
    )

    async def _branch_veto(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(names)
        return {name: [branch_holder] for name in names if name == "alerts_exta"}

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("alerts", extensions=[["exta"]])
            instance.app.tools.register_delete_referee(_branch_veto)
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("alerts")
            assert caught.value.message == (
                "preset 'alerts' cannot be deleted — held by:\n"
                "- fixture holder 'relay' names 'alerts_exta'\n"
                "remove those references first"
            )
            # The veto is asked once, for the preset and its branch together.
            assert asked == [frozenset({"alerts", "alerts_exta"})]
            assert instance.app.preset_manager.is_registered("alerts")
            assert "alerts_exta" in await instance.app.tools.get_tools()

    asyncio.run(run())


def test_every_delete_cascade_runs_for_the_preset_and_each_branch(versioning_pg) -> None:
    first: list[str] = []
    second: list[str] = []

    async def _first(name: str) -> None:
        first.append(name)

    async def _second(name: str) -> None:
        second.append(name)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("alerts", extensions=[["exta"]])
            instance.app.tools.register_delete_cascade(_first)
            instance.app.tools.register_delete_cascade(_second)
            await preset_ops.delete_preset("alerts")
            assert first == ["alerts", "alerts_exta"]
            assert second == ["alerts", "alerts_exta"]

    asyncio.run(run())


def test_the_delete_clears_the_overlay_row_of_the_preset_and_each_branch(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("alerts", extensions=[["exta"]])
            meta = instance.app.tool_meta.store
            for name in ("alerts", "alerts_exta"):
                await meta.upsert_meta(name, display_name=name, folder_id=None, tags=[], hidden=True)
            await preset_ops.delete_preset("alerts")
            assert await meta.get_meta("alerts") is None
            assert await meta.get_meta("alerts_exta") is None

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_delete_of_a_record_whose_name_a_live_tool_holds_removes_nothing(versioning_pg) -> None:
    asked: list[frozenset[str]] = []
    cleaned: list[str] = []

    async def _holds_weather(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(names)
        return {name: [_ITEM_HOLDER] for name in names}

    async def _cleanup(name: str) -> None:
        cleaned.append(name)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # A stored preset whose name is a live tool rehydrates into quarantine; the live tool,
            # its overlay rows and whatever a plugin keeps against its name are not the record's.
            await _store_and_rehydrate("weather", "echo")
            meta = instance.app.tool_meta.store
            for name in ("weather", "weather_exta"):
                await meta.upsert_meta(name, display_name=name, folder_id=None, tags=[], hidden=True)
            instance.app.tools.register_delete_referee(_holds_weather)
            instance.app.tools.register_delete_cascade(_cleanup)
            result = await preset_ops.delete_preset("weather")
            assert result["deleted"] is True
            assert asked == [frozenset()]
            assert cleaned == []
            assert await meta.get_meta("weather") is not None
            assert await meta.get_meta("weather_exta") is not None
            with pytest.raises(DocumentNotFoundError):
                await instance.app.versioning.store.get("preset", "weather")
            assert not instance.app.preset_manager.is_quarantined("weather")
            assert await instance.app.tools.has_tool("weather")

    asyncio.run(run())


# -- the platform's own holders of a deleted name -------------------------------------------


_NAMES_P = {"plan": {"steps": [{"id": "s1", "tool": "p"}]}}


def _serve_hook(monkeypatch: pytest.MonkeyPatch, target: str, tool_kwargs: dict[str, Any]) -> None:
    import tai42_skeleton.hooks.cache as hooks_cache

    async def list_hooks() -> dict[str, Any]:
        return {
            "relay-hook": SimpleNamespace(
                name="relay-hook", target_kind="tool", target_name=target, tool_kwargs=tool_kwargs
            )
        }

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=list_hooks))
    registered_records(monkeypatch, {"hooks": {"relay-hook": FixtureRecord(owner="deployment")}})


def _hook_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _serve_hook(monkeypatch, "p", {})
    return "hook 'relay-hook' targets 'p'"


def _hook_arguments_hold_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _serve_hook(monkeypatch, "plan_tool", _NAMES_P)
    return "hook 'relay-hook' names 'p' at tool_kwargs > step 's1'"


def _serve_schedule(monkeypatch: pytest.MonkeyPatch, target: str, kwargs: dict[str, Any]) -> None:
    import tai42_skeleton.operations.schedules as schedules_mod

    async def export() -> list[ScheduleRecord]:
        return [
            ScheduleRecord(
                name="nightly",
                target_kind="tool",
                target_name=target,
                kwargs=kwargs,
                cadence=IntervalCadence(every=30.0),
                paused=False,
                ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
            )
        ]

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", export)
    registered_records(monkeypatch, {"schedules": {"nightly": FixtureRecord(owner="deployment")}})


def _schedule_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _serve_schedule(monkeypatch, "p", {})
    return "schedule 'nightly' fires 'p'"


def _schedule_arguments_hold_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _serve_schedule(monkeypatch, "plan_tool", _NAMES_P)
    return "schedule 'nightly' names 'p' at tool_kwargs > step 's1'"


def _agent_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    from tai42_contract.sessions import AgentTemplateBody

    from tai42_skeleton.sessions.template_store import AgentTemplateStore

    async def list_active(_self: Any) -> dict[str, tuple[int, AgentTemplateBody]]:
        return {"assistant": (1, AgentTemplateBody(kind="probe", instructions="i", tools=["p"]))}

    monkeypatch.setattr(AgentTemplateStore, "list_active", list_active)
    registered_records(monkeypatch, {"agents": {"assistant": FixtureRecord(owner="deployment")}})
    return "agent 'assistant' lists 'p' among its tools"


def _sub_mcp_app_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    from tai42_contract.sub_mcp import RouteConfig

    import tai42_skeleton.sub_mcp.store as sub_mcp_store

    store = sub_mcp_store.InMemorySubMcpStore()
    store._routes["utilities"] = RouteConfig(tools=["echo", "p"], transport="http")
    monkeypatch.setattr(sub_mcp_store, "get_sub_mcp_store", lambda: store)
    return "sub-MCP app 'utilities' serves 'p'"


def _conversation_config_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    async def configs() -> tuple[dict[tuple[str, str], Any], int]:
        return {("tool", "p"): object()}, 0

    manager = _RoutesManager()
    manager.durable = True
    manager.target_configs = SimpleNamespace(list=configs)
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: manager)
    return "conversation config of tool 'p'"


def _park_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    import tai42_kit.clients as kit_clients

    from tai42_skeleton.interactions.store import InteractionStore

    async def parked(_self: Any, _redis: Any) -> list[str]:
        return ["p"]

    async def due(_self: Any, _redis: Any) -> list[str]:
        return []

    configure_interactions_store(monkeypatch)
    reset_all_settings()
    monkeypatch.setattr(kit_clients, "client_ctx", client_ctx_yielding(object()))
    monkeypatch.setattr(InteractionStore, "parked_continuation_tools", parked)
    monkeypatch.setattr(InteractionStore, "continuation_due_tools", due)
    return "1 parked interaction park resuming into 'p'"


def _serve_states(monkeypatch: pytest.MonkeyPatch, *, records: int, waiting: list[tuple[int, str, str]]) -> None:
    import tai42_skeleton.states.db as states_db
    import tai42_skeleton.states.store as states_store

    async def outstanding(_self: Any, _targets: list[str]) -> list[Any]:
        return []

    async def counts(_self: Any, _kind: str, names: list[str]) -> dict[str, int]:
        return {name: records for name in names if name == "p" and records}

    async def calls(_self: Any, _tools: list[str]) -> list[tuple[int, str, str]]:
        return waiting

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_outstanding_on_targets", outstanding)
    monkeypatch.setattr(states_store.PostgresStatesStore, "count_records_for_targets", counts)
    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_calls_waiting_on", calls)


def _state_records_hold_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _serve_states(monkeypatch, records=2, waiting=[])
    return "2 state records under target tool/p"


def _deferred_call_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _serve_states(monkeypatch, records=0, waiting=[(7, "calls", "p")])
    return "pending state save 7 (calls) has yet to run its deferred call of 'p'"


def _tool_extensions_entry_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setitem(instance.app.admin.live_manifest_typed.tool_extensions, "p", [["exta"]])
    return "tool-extensions map entry for 'p'"


def _route_holds_p(monkeypatch: pytest.MonkeyPatch) -> str:
    _bind_routes(monkeypatch, _Route("r1", "p"))
    registered_records(monkeypatch, {"routes": {"r1": FixtureRecord(owner="deployment")}})
    return "conversation route 'r1' targets 'p'"


@pytest.mark.usefixtures("admin_caller")
@pytest.mark.parametrize(
    "hold",
    [
        pytest.param(_hook_holds_p, id="hook"),
        pytest.param(_hook_arguments_hold_p, id="hook-arguments"),
        pytest.param(_schedule_holds_p, id="schedule"),
        pytest.param(_schedule_arguments_hold_p, id="schedule-arguments"),
        pytest.param(_agent_holds_p, id="agent"),
        pytest.param(_sub_mcp_app_holds_p, id="sub-mcp-app"),
        pytest.param(_conversation_config_holds_p, id="conversation-config"),
        pytest.param(_park_holds_p, id="parked-interaction"),
        pytest.param(_state_records_hold_p, id="state-records"),
        pytest.param(_deferred_call_holds_p, id="deferred-call"),
        pytest.param(_tool_extensions_entry_holds_p, id="tool-extensions"),
        pytest.param(_route_holds_p, id="conversation-route"),
    ],
)
def test_a_platform_holder_of_the_preset_refuses_the_delete_and_the_preview_lists_it(
    versioning_pg, monkeypatch: pytest.MonkeyPatch, hold: Callable[[pytest.MonkeyPatch], str]
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            summary = hold(monkeypatch)
            preview = await preset_ops.preset_referees(name="p", action="delete")
            assert summary in [holder["summary"] for holder in preview["holders"]]
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("p")
            assert f"- {summary}\n" in caught.value.message
            assert instance.app.preset_manager.is_registered("p")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_setting_naming_the_preset_refuses_the_delete_and_the_preview_lists_it(
    versioning_pg, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = f"setting {HANDLER_ENV!r} names 'p' at handler"

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("p")
            serve_stored_settings(monkeypatch, {HANDLER_ENV: json.dumps({"tool": "p", "tool_kwargs": {}})})
            preview = await preset_ops.preset_referees(name="p", action="delete")
            assert [holder["summary"] for holder in preview["holders"]] == [summary]
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("p")
            assert f"- {summary}\n" in caught.value.message
            assert instance.app.preset_manager.is_registered("p")

    with prompted_settings_registered():
        asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
@pytest.mark.parametrize("composed", ["leaf", "leaf_exta"], ids=["the-preset", "a-branch"])
def test_a_stored_preset_composing_a_removed_name_refuses_the_delete_and_the_preview_lists_it(
    versioning_pg, composed: str
) -> None:
    composer = holder_kinds.PRESET.holder(name="composer", summary=f"preset 'composer' composes {composed!r}")

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _create("leaf", "weather", fixed_kwargs={"units": "v"}, extensions=[["exta"]])
            await store_preset_body("composer", "plan_tool", {"plan": {"refs": [composed]}})
            preview = await preset_ops.preset_referees(name="leaf", action="delete")
            assert preview == {"action": "delete", "holders": [composer.model_dump()]}
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("leaf")
            assert caught.value.message == (
                "preset 'leaf' cannot be deleted — held by:\n"
                f"- preset 'composer' composes {composed!r}\n"
                "remove those references first"
            )
            assert caught.value.extra == {"holders": preview["holders"]}
            assert instance.app.preset_manager.is_registered("leaf")
            assert "leaf_exta" in await instance.app.tools.get_tools()

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_quarantined_delete_takes_no_holder_of_the_live_tool_of_its_name(
    versioning_pg, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tai42_skeleton.hooks.cache as hooks_cache

    async def list_hooks() -> dict[str, Any]:
        return {
            "relay-hook": SimpleNamespace(name="relay-hook", target_kind="tool", target_name="weather", tool_kwargs={})
        }

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            # A stored preset whose name is a live tool rehydrates into quarantine; the hook, the
            # tool-extensions entry and the setting hold the live tool, not the record.
            body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[])
            await instance.app.versioning.store.create(
                "preset", "weather", body.model_dump(), ownership=DEPLOYMENT_PRESET_FIELDS
            )
            await instance.app.preset_manager.rehydrate()
            assert instance.app.preset_manager.is_quarantined("weather")
            monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=list_hooks))
            registered_records(monkeypatch, {"hooks": {"relay-hook": FixtureRecord(owner="deployment")}})
            monkeypatch.setitem(instance.app.admin.live_manifest_typed.tool_extensions, "weather", [["exta"]])
            serve_stored_settings(monkeypatch, {HANDLER_ENV: json.dumps({"tool": "weather", "tool_kwargs": {}})})
            assert (await preset_ops.preset_referees(name="weather", action="delete"))["holders"] == []
            result = await preset_ops.delete_preset("weather")
            assert result["deleted"] is True
            assert not instance.app.preset_manager.is_quarantined("weather")

    with prompted_settings_registered():
        asyncio.run(run())


# -- a conflicted record whose name no live tool holds ---------------------------------------


@pytest.mark.usefixtures("admin_caller")
def test_a_base_missing_record_held_by_a_plugin_is_refused_and_the_referee_asked_with_its_name(
    versioning_pg,
) -> None:
    asked: list[frozenset[str]] = []
    cleaned: list[str] = []

    async def _holds(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        asked.append(names)
        return {name: [_ITEM_HOLDER] for name in names}

    async def _cleanup(name: str) -> None:
        cleaned.append(name)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _store_and_rehydrate("relay", "absent_base")
            instance.app.tools.register_delete_referee(_holds)
            instance.app.tools.register_delete_cascade(_cleanup)
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("relay")
            assert caught.value.message == (
                "preset 'relay' cannot be deleted — held by:\n- item 'n1' binding references it\n"
                "remove those references first"
            )
            assert asked == [frozenset({"relay"})]
            assert cleaned == []
            assert instance.app.preset_manager.is_quarantined("relay")
            assert (await instance.app.versioning.store.get("preset", "relay")).name == "relay"

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_a_base_missing_record_named_by_a_hook_is_refused(versioning_pg, monkeypatch: pytest.MonkeyPatch) -> None:
    import tai42_skeleton.hooks.cache as hooks_cache

    async def list_hooks() -> dict[str, Any]:
        return {
            "relay-hook": SimpleNamespace(name="relay-hook", target_kind="tool", target_name="relay", tool_kwargs={})
        }

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _store_and_rehydrate("relay", "absent_base")
            monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=list_hooks))
            registered_records(monkeypatch, {"hooks": {"relay-hook": FixtureRecord(owner="deployment")}})
            with pytest.raises(ConflictError) as caught:
                await preset_ops.delete_preset("relay")
            assert "- hook 'relay-hook' targets 'relay'\n" in caught.value.message
            assert instance.app.preset_manager.is_quarantined("relay")

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_an_unheld_base_missing_record_is_deleted_cascaded_and_its_overlay_row_cleared(versioning_pg) -> None:
    cleaned: list[str] = []

    async def _cleanup(name: str) -> None:
        cleaned.append(name)

    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _store_and_rehydrate("relay", "absent_base")
            meta = instance.app.tool_meta.store
            await meta.upsert_meta("relay", display_name="relay", folder_id=None, tags=[], hidden=True)
            instance.app.tools.register_delete_referee(_allows)
            instance.app.tools.register_delete_cascade(_cleanup)
            result = await preset_ops.delete_preset("relay")
            assert result["deleted"] is True
            assert cleaned == ["relay"]
            assert await meta.get_meta("relay") is None
            assert not instance.app.preset_manager.is_quarantined("relay")

    asyncio.run(run())


# -- the preview door over a conflicted record ------------------------------------------------


@pytest.mark.usefixtures("admin_caller")
@pytest.mark.parametrize(
    ("name", "base_tool", "holder_summaries"),
    [("weather", "echo", []), ("relay", "absent_base", ["item 'n1' binding references it"])],
    ids=["live-tool-holds-the-name", "base-missing"],
)
def test_the_delete_preview_of_a_conflicted_record_reads_the_names_its_delete_removes(
    versioning_pg, name: str, base_tool: str, holder_summaries: list[str]
) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _store_and_rehydrate(name, base_tool)
            instance.app.tools.register_delete_referee(_blocks)
            preview = await preset_ops.preset_referees(name=name, action="delete")
            assert [holder["summary"] for holder in preview["holders"]] == holder_summaries

    asyncio.run(run())


@pytest.mark.usefixtures("admin_caller")
def test_the_rename_preview_of_a_conflicted_record_is_refused_as_its_rename_is(versioning_pg) -> None:
    async def run() -> None:
        async with instance.app.app_context(_manifest()):
            await _store_and_rehydrate("relay", "absent_base")
            with pytest.raises(ConflictError) as caught:
                await preset_ops.preset_referees(name="relay", action="rename")
            assert caught.value.message == ("preset 'relay' is conflicted: tool absent_base does not exist (deleted)")

    asyncio.run(run())
