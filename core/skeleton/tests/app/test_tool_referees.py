"""The tool-rename referee registry and the platform-internal referees.

Covers the ``ToolRenameRefereeRegistry`` body behind
``app.tools.register_rename_referee`` (register / duplicate-raise / snapshot / reset),
the platform arming every referee of tool names on the rename and the delete seam and every
other referee for the owned kind it answers, a schedule, a hook and a conversation route holding
the agent or the session they target, a route holding the stored files it names, the connections
holding their connector and a shared one of them, an agent and a custom connector holding the
sandbox profile they name, a custom connector holding the variables it reads, and each
platform-internal referee answering on a LIVE reference: a schedule firing the name, a hook
targeting it, the arguments of either naming it, a conversation route pointing at it, a conversation
config of it, an agent listing it, a sub-MCP app serving it, a parked interaction whose resume
continuation is it, state records or a pending save under it, and a deferred call of it still to
run. The parks referee walks the FULL ``pending:expiry`` index — a target park seeded BEYOND the
``list_pending`` cap is still found, proving the referee never inherits that audit's 500-member
ceiling.

Generic fixtures only (echo / alerts / acme). A referee raising is a LOUD failure the
gates must never swallow — asserted at the seam.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord
from tai42_contract.connectors import types as contract_types
from tai42_contract.connectors.providers import ConnectorNoun
from tai42_contract.connectors.store import StoredConnection
from tai42_contract.connectors.types import CustomConnectorRecord, DefinitionField, register_connector_type
from tai42_contract.conversations.routes import ApiConversationRoute
from tai42_contract.interactions import AnswerFormat, InteractionRequest
from tai42_contract.sessions import AgentTemplateBody
from tai42_contract.sub_mcp import RouteConfig
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ReferenceHolder, ToolDeleteReferee, ToolRenameReferee
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance, tool_referees
from tai42_skeleton.connectors.custom import store as custom_store
from tai42_skeleton.connectors.providers import registry
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.connectors.types import MCP_COMMAND
from tai42_skeleton.interactions import InteractionStore
from tai42_skeleton.interactions.store.address import AskAddress
from tai42_skeleton.interactions.store.reads import _PENDING_LIST_DEFAULT_LIMIT
from tai42_skeleton.sessions.template_store import AgentTemplateStore
from tai42_skeleton.tools.rename_referees import ToolRenameRefereeRegistry

from .._interactions_store import configure_interactions_store
from .._process_app import run_in_app_context
from ..connectors._connections_pg import stored
from ..connectors.conftest import installed, make_oauth_descriptor
from ..connectors.custom._records import custom_record

RELAY = "relay_0a1b2c3d"
SHARED, PRIVATE, REVOKED, GONE, ABSENT = (f"{n}1111111-1111-4111-8111-111111111111" for n in range(1, 6))

# -- registry ----------------------------------------------------------------


def _every_park(_address: AskAddress) -> bool:
    return True


async def _empty(_names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {}


async def _holder(names: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    return {name: [ReferenceHolder(kind="hook", tag="hooks", name="h", summary="hook 'h'")] for name in names}


async def _ask(referee: ToolRenameReferee, name: str) -> list[ReferenceHolder]:
    """``referee``'s holders of ``name`` alone; a name it leaves out has none."""
    answer = await referee(frozenset({name}))
    assert set(answer) <= {name}
    return answer.get(name, [])


def test_registry_collects_and_snapshots() -> None:
    reg = ToolRenameRefereeRegistry()
    assert reg.all() == []
    reg.register(_empty)
    reg.register(_holder)
    assert reg.all() == [_empty, _holder]
    # ``all()`` is a snapshot copy — mutating it never touches the registry.
    reg.all().clear()
    assert reg.all() == [_empty, _holder]


def test_registry_rejects_duplicate_provider() -> None:
    reg = ToolRenameRefereeRegistry()
    reg.register(_empty)
    with pytest.raises(ValueError, match="already registered"):
        reg.register(_empty)


def test_registry_reset_clears() -> None:
    reg = ToolRenameRefereeRegistry()
    reg.register(_empty)
    reg.reset()
    assert reg.all() == []


# The facet round-trip (``app.tools.register_rename_referee`` / ``rename_referees()``)
# is exercised through a live app in ``tests/operations/test_rename_referees_ops.py``,
# where a booted ``app_context`` guarantees a serving core for the facet to forward to.


# -- platform referee: schedules ---------------------------------------------


# The referee reads each schedule's fired tool from the exported ``ScheduleRecord.tool`` —
# the backend splits it out of its own tool-name key, whatever that key is — so an
# OPERATOR-NAMED schedule (a name outside the derived ``<tool>_<hex>`` convention) that
# fires the renamed tool is caught, not silently missed.
_BACKEND_OWN_TOOL_KEY = "fake_backend_target"


def _record(name: str, tool: str, *, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name=name,
        target_kind="tool",
        target_name=tool,
        kwargs={"to": "x"},
        cadence=IntervalCadence(every=30.0),
        paused=paused,
        ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
    )


async def test_schedule_referee_blocks_on_operator_named_schedule(monkeypatch) -> None:
    """An operator-named schedule (name NOT following ``<tool>_<hex>``) firing ``echo``
    blocks a rename of ``echo``; a paused such schedule counts too (it is resumable);
    a schedule firing a different tool does not."""

    async def fake_export() -> list[ScheduleRecord]:
        return [
            _record("nightly-cleanup", "echo"),  # operator-named, fires echo -> blocks
            _record("weekly-digest", "echo", paused=True),  # paused but resumable -> blocks
            _record("echo_0123456789ab", "alerts"),  # echo-shaped NAME but fires alerts -> no block
            _record("alerts-run", "alerts"),  # unrelated tool -> no block
        ]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    holders = await _ask(tool_referees._schedule_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="schedule",
            tag="schedules",
            name="nightly-cleanup",
            summary="schedule 'nightly-cleanup' fires 'echo'",
            owned_kind="schedules",
        ),
        ReferenceHolder(
            kind="schedule",
            tag="schedules",
            name="weekly-digest",
            summary="schedule 'weekly-digest' fires 'echo'",
            owned_kind="schedules",
        ),
    ]


async def test_schedule_referee_answers_every_asked_name_from_one_export(monkeypatch) -> None:
    exports: list[None] = []

    async def fake_export() -> list[ScheduleRecord]:
        exports.append(None)
        return [_record("nightly", "echo"), _record("hourly", "alerts"), _record("weekly", "other")]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    answer = await tool_referees._schedule_referee(frozenset({"echo", "alerts", "unused"}))
    assert answer == {
        "echo": [
            ReferenceHolder(
                kind="schedule",
                tag="schedules",
                name="nightly",
                summary="schedule 'nightly' fires 'echo'",
                owned_kind="schedules",
            )
        ],
        "alerts": [
            ReferenceHolder(
                kind="schedule",
                tag="schedules",
                name="hourly",
                summary="schedule 'hourly' fires 'alerts'",
                owned_kind="schedules",
            )
        ],
    }
    assert len(exports) == 1


async def test_schedule_referee_reads_the_tool_field_whatever_the_backend_key(monkeypatch) -> None:
    """The record's kwargs carry no tool-name key at all (the backend split its own,
    non-default key out); the referee reads ``tool``."""

    async def fake_export() -> list[ScheduleRecord]:
        record = _record("nightly", "echo")
        assert _BACKEND_OWN_TOOL_KEY not in record.kwargs
        assert "backend_tool_name" not in record.kwargs
        return [record]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    assert await _ask(tool_referees._schedule_referee, "echo") == [
        ReferenceHolder(
            kind="schedule",
            tag="schedules",
            name="nightly",
            summary="schedule 'nightly' fires 'echo'",
            owned_kind="schedules",
        )
    ]


async def test_schedule_referee_empty_when_no_match(monkeypatch) -> None:
    async def fake_export() -> list[ScheduleRecord]:
        return [_record("alerts-run", "alerts"), _record("echoes", "echoish")]

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    assert await _ask(tool_referees._schedule_referee, "echo") == []


async def test_schedule_referee_feature_off_is_empty(monkeypatch) -> None:
    from tai42_skeleton.operations import NotSupportedError

    async def fake_export() -> list[ScheduleRecord]:
        raise NotSupportedError("schedules off")

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    assert await _ask(tool_referees._schedule_referee, "echo") == []


async def test_schedule_referee_raises_when_export_tool_absent_with_markers_present(monkeypatch) -> None:
    """The backend is installed (marker tools present) but registers no
    ``backend_export_schedules``: its schedules' dispatch targets cannot be read, so the
    rename is blocked LOUDLY — never a silent "no holders"."""
    from tai42_skeleton.tools.binding import UnknownToolError

    async def fake_export() -> list[ScheduleRecord]:
        raise UnknownToolError("backend_export_schedules")

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    with pytest.raises(RuntimeError, match="registers no 'backend_export_schedules'"):
        await _ask(tool_referees._schedule_referee, "echo")


async def test_schedule_referee_propagates_an_unreadable_export(monkeypatch) -> None:
    """An export that is not ``list[ScheduleRecord]`` fails inside ``export_schedules_raw``;
    the referee lets it propagate, so the rename is blocked loudly."""
    from tai42_skeleton.operations import OperationFailedError

    async def fake_export() -> list[ScheduleRecord]:
        raise OperationFailedError("records that are not ScheduleRecord")

    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    with pytest.raises(OperationFailedError):
        await _ask(tool_referees._schedule_referee, "echo")


# -- platform referee: hooks -------------------------------------------------


async def test_hook_referee_blocks_on_matching_tool(monkeypatch) -> None:
    hooks: dict[str, object] = {
        "h1": SimpleNamespace(name="alerts-hook", target_kind="tool", target_name="echo", tool_kwargs={}),
        "h2": SimpleNamespace(name="other-hook", target_kind="tool", target_name="alerts", tool_kwargs={}),
    }

    async def fake_list_hooks() -> dict[str, object]:
        return hooks

    import tai42_skeleton.hooks.cache as hooks_cache

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=fake_list_hooks))
    holders = await _ask(tool_referees._hook_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="hook",
            tag="hooks",
            name="alerts-hook",
            summary="hook 'alerts-hook' targets 'echo'",
            owned_kind="hooks",
        )
    ]


async def test_hook_and_schedule_referees_name_the_branch_tool_they_hold(monkeypatch) -> None:
    async def fake_list_hooks() -> dict[str, object]:
        return {"h1": SimpleNamespace(name="relay-hook", target_kind="tool", target_name="echo_ext", tool_kwargs={})}

    async def fake_export() -> list[ScheduleRecord]:
        return [_record("nightly", "echo_ext")]

    import tai42_skeleton.hooks.cache as hooks_cache
    import tai42_skeleton.operations.schedules as schedules_mod

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=fake_list_hooks))
    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    asked = frozenset({"echo", "echo_ext"})
    hooks = await tool_referees._hook_referee(asked)
    schedules = await tool_referees._schedule_referee(asked)
    assert [holder.summary for holder in hooks["echo_ext"]] == ["hook 'relay-hook' targets 'echo_ext'"]
    assert [holder.summary for holder in schedules["echo_ext"]] == ["schedule 'nightly' fires 'echo_ext'"]


# -- platform referees: the arguments of a schedule and a hook ----------------


_PLAN_MANIFEST = {"tools": [{"title": "fx", "module": "tests.presets._fixtures", "include": ["plan_tool", "echo"]}]}


def _plan(*tools: str) -> dict[str, Any]:
    return {"plan": {"steps": [{"id": f"s{place}", "tool": tool} for place, tool in enumerate(tools)]}}


def _summaries(answer: dict[str, list[ReferenceHolder]]) -> dict[str, list[tuple[str, dict[str, str | int]]]]:
    return {name: [(holder.summary, holder.locator) for holder in holders] for name, holders in answer.items()}


def test_schedule_referee_names_each_tool_the_arguments_name_at_its_place(monkeypatch) -> None:
    import tai42_skeleton.operations.schedules as schedules_mod

    stamped = {"backend_schedule": "30", "backend_schedule_name": "nightly"}

    async def fake_export() -> list[ScheduleRecord]:
        return [
            _record("nightly", "plan_tool").model_copy(update={"kwargs": {**_plan("alerts", "status"), **stamped}}),
            _record("weekly", "alerts"),
            _record("assistant-run", "plan_tool").model_copy(
                update={"target_kind": "agent", "kwargs": _plan("alerts")}
            ),
        ]

    async def body() -> None:
        monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
        answer = await tool_referees._schedule_referee(frozenset({"alerts", "plan_tool"}))
        assert _summaries(answer) == {
            "plan_tool": [("schedule 'nightly' fires 'plan_tool'", {})],
            "alerts": [
                ("schedule 'nightly' names 'alerts' at tool_kwargs > step 's0'", {"site": "tool_kwargs > step 's0'"}),
                ("schedule 'weekly' fires 'alerts'", {}),
            ],
        }

    run_in_app_context(_PLAN_MANIFEST, body)


def test_hook_referee_names_each_tool_the_arguments_name_at_its_place(monkeypatch) -> None:
    import tai42_skeleton.hooks.cache as hooks_cache

    async def fake_list_hooks() -> dict[str, object]:
        return {
            "h1": SimpleNamespace(
                name="relay", target_kind="tool", target_name="plan_tool", tool_kwargs=_plan("status", "alerts")
            ),
            "h2": SimpleNamespace(name="agent-hook", target_kind="agent", target_name="alerts", tool_kwargs={}),
        }

    async def body() -> None:
        monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=fake_list_hooks))
        answer = await tool_referees._hook_referee(frozenset({"alerts"}))
        assert _summaries(answer) == {
            "alerts": [("hook 'relay' names 'alerts' at tool_kwargs > step 's1'", {"site": "tool_kwargs > step 's1'"})]
        }

    run_in_app_context(_PLAN_MANIFEST, body)


def test_a_model_call_on_a_schedule_holds_each_tool_its_tools_list_names(monkeypatch) -> None:
    import tai42_skeleton.operations.schedules as schedules_mod

    async def fake_export() -> list[ScheduleRecord]:
        return [_record("nightly", "model_call").model_copy(update={"kwargs": {"tools": ["status", "alerts"]}})]

    async def body() -> None:
        monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
        answer = await tool_referees._schedule_referee(frozenset({"alerts"}))
        assert [holder.summary for holder in answer["alerts"]] == [
            "schedule 'nightly' names 'alerts' at tool_kwargs > tools[1]"
        ]

    run_in_app_context(_PLAN_MANIFEST, body)


def test_a_hook_whose_arguments_cannot_be_read_fails_the_referee(monkeypatch) -> None:
    import tai42_skeleton.hooks.cache as hooks_cache

    async def fake_list_hooks() -> dict[str, object]:
        return {
            "h1": SimpleNamespace(
                name="relay", target_kind="tool", target_name="plan_tool", tool_kwargs={"plan": "not a plan"}
            )
        }

    async def body() -> None:
        monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=fake_list_hooks))
        with pytest.raises(ValueError, match="plan must be an object"):
            await tool_referees._hook_referee(frozenset({"alerts"}))

    run_in_app_context(_PLAN_MANIFEST, body)


# -- platform referee: conversation configs -----------------------------------


def _conversation_configs(monkeypatch, *keys: tuple[str, str], unreadable: int = 0, durable: bool = True) -> None:
    import tai42_skeleton.conversations.cache as cache_mod

    async def _list() -> tuple[dict[tuple[str, str], object], int]:
        if not durable:
            raise AssertionError("a referee whose feature is off reads no store")
        return {key: object() for key in keys}, unreadable

    manager = SimpleNamespace(durable=durable, target_configs=SimpleNamespace(list=_list))
    monkeypatch.setattr(cache_mod, "get_conversations_manager", lambda: manager)


async def test_conversation_config_referee_names_the_config_of_a_tool_target_alone(monkeypatch) -> None:
    _conversation_configs(monkeypatch, ("tool", "echo"), ("agent", "echo"), ("tool", "alerts"))
    assert await _ask(tool_referees._conversation_config_referee, "echo") == [
        ReferenceHolder(
            kind="conversation config",
            tag="conversations",
            name="echo",
            locator={"target_kind": "tool"},
            summary="conversation config of tool 'echo'",
        )
    ]


async def test_conversation_config_referee_raises_on_an_unreadable_config(monkeypatch) -> None:
    _conversation_configs(monkeypatch, unreadable=1)
    with pytest.raises(RuntimeError, match="1 stored conversation config"):
        await _ask(tool_referees._conversation_config_referee, "echo")


async def test_conversation_config_referee_with_no_durable_store_reads_nothing(monkeypatch) -> None:
    _conversation_configs(monkeypatch, durable=False)
    assert await _ask(tool_referees._conversation_config_referee, "echo") == []


# -- platform referee: agents --------------------------------------------------


def _agents(monkeypatch, **tools: Any) -> list[None]:
    """Serve one active template per name, its ``tools`` as given; records each read of the store."""
    reads: list[None] = []

    async def _list_active(self) -> dict[str, tuple[int, AgentTemplateBody]]:
        reads.append(None)
        return {
            name: (3, AgentTemplateBody(kind="probe", instructions="i", tools=given)) for name, given in tools.items()
        }

    monkeypatch.setattr(AgentTemplateStore, "list_active", _list_active)
    return reads


async def test_agent_referee_names_each_agent_listing_an_asked_tool(monkeypatch, versioning_pg) -> None:
    reads = _agents(
        monkeypatch,
        writer=["echo", "alerts", "echo"],
        assistant=["echo"],
        patterned=["ech*"],
        reader="all-readable",
        plain=None,
    )
    answer = await tool_referees._agent_referee(frozenset({"echo", "alerts", "unused"}))
    assert {name: [holder.name for holder in holders] for name, holders in answer.items()} == {
        "echo": ["assistant", "writer"],
        "alerts": ["writer"],
    }
    assert answer["alerts"] == [
        ReferenceHolder(
            kind="agent",
            tag="agents",
            name="writer",
            summary="agent 'writer' lists 'alerts' among its tools",
            owned_kind="agents",
        )
    ]
    assert len(reads) == 1


async def test_agent_referee_with_no_store_reads_nothing(monkeypatch) -> None:
    import tai42_kit.db as kit_db

    reads = _agents(monkeypatch, assistant=["echo"])
    monkeypatch.setattr(kit_db, "component_store_configured", lambda _component: False)
    assert await _ask(tool_referees._agent_referee, "echo") == []
    assert reads == []


# -- platform referee: sub-MCP apps --------------------------------------------


async def test_sub_mcp_referee_names_each_app_serving_an_asked_tool(monkeypatch) -> None:
    import tai42_skeleton.sub_mcp.store as sub_mcp_store

    store = sub_mcp_store.InMemorySubMcpStore()
    monkeypatch.setattr(sub_mcp_store, "get_sub_mcp_store", lambda: store)
    await store.save_route("utilities", RouteConfig(tools=["echo", "alerts", "echo"], transport="http"))
    await store.save_route("relay", RouteConfig(tools=["echo"], transport="sse"))
    await store.save_route("status", RouteConfig(tools=["other"], transport="http"))
    answer = await tool_referees._sub_mcp_referee(frozenset({"echo", "alerts"}))
    assert {name: [holder.name for holder in holders] for name, holders in answer.items()} == {
        "echo": ["relay", "utilities"],
        "alerts": ["utilities"],
    }
    assert answer["alerts"] == [
        ReferenceHolder(
            kind="sub-MCP app", tag="sub-mcp", name="utilities", summary="sub-MCP app 'utilities' serves 'alerts'"
        )
    ]


# -- platform referee: conversation routes -----------------------------------


async def test_conversation_route_referee_blocks_on_tool_target(monkeypatch) -> None:
    routes: dict[str, object] = {
        "r1": SimpleNamespace(route_name="acme-route", target_kind="tool", target_name="echo"),
        "r2": SimpleNamespace(route_name="agent-route", target_kind="agent", target_name="echo"),
        "r3": SimpleNamespace(route_name="other-route", target_kind="tool", target_name="alerts"),
    }

    async def fake_list_routes() -> tuple[dict[str, object], int]:
        return routes, 0

    import tai42_skeleton.conversations as conversations_mod

    monkeypatch.setattr(
        conversations_mod, "get_conversations_manager", lambda: SimpleNamespace(list_routes=fake_list_routes)
    )
    holders = await _ask(tool_referees._conversation_route_referee, "echo")
    # Only the tool-kind route targeting the name blocks; an agent-kind route with the
    # same target_name does not.
    assert holders == [
        ReferenceHolder(
            kind="conversation route",
            tag="conversations",
            name="acme-route",
            summary="conversation route 'acme-route' targets 'echo'",
            owned_kind="routes",
        )
    ]


async def test_conversation_route_referee_groups_each_route_under_its_target_by_route_name(monkeypatch) -> None:
    routes: dict[str, object] = {
        "r1": SimpleNamespace(route_name="zeta-route", target_kind="tool", target_name="echo"),
        "r2": SimpleNamespace(route_name="beta-route", target_kind="tool", target_name="echo_exta"),
        "r3": SimpleNamespace(route_name="alpha-route", target_kind="tool", target_name="echo"),
    }

    async def fake_list_routes() -> tuple[dict[str, object], int]:
        return routes, 0

    import tai42_skeleton.conversations as conversations_mod

    monkeypatch.setattr(
        conversations_mod, "get_conversations_manager", lambda: SimpleNamespace(list_routes=fake_list_routes)
    )
    answer = await tool_referees._conversation_route_referee(frozenset({"echo", "echo_exta"}))
    assert {name: [holder.summary for holder in holders] for name, holders in answer.items()} == {
        "echo": ["conversation route 'alpha-route' targets 'echo'", "conversation route 'zeta-route' targets 'echo'"],
        "echo_exta": ["conversation route 'beta-route' targets 'echo_exta'"],
    }


def _stored_routes(monkeypatch, *routes: SimpleNamespace, unreadable: int = 0) -> None:
    import tai42_skeleton.conversations as conversations_mod

    async def _list() -> tuple[dict[str, object], int]:
        return {route.route_name: route for route in routes}, unreadable

    monkeypatch.setattr(conversations_mod, "get_conversations_manager", lambda: SimpleNamespace(list_routes=_list))


@pytest.mark.parametrize(
    "referee",
    [
        tool_referees._conversation_route_referee,
        tool_referees._conversation_route_agent_referee,
        tool_referees._conversation_route_session_referee,
    ],
)
async def test_a_route_target_referee_raises_on_an_unreadable_route(monkeypatch, referee: ToolDeleteReferee) -> None:
    _stored_routes(monkeypatch, unreadable=1)
    with pytest.raises(RuntimeError, match="1 stored conversation route"):
        await _ask(referee, "echo")


async def test_the_route_file_referee_names_each_place_a_route_names_an_asked_file(monkeypatch) -> None:
    import tai42_skeleton.conversations.cache as conversations_cache

    def _route(name: str, **expressions: Any) -> ApiConversationRoute:
        return ApiConversationRoute(
            route_name=name,
            door="api:conversations-messages",
            target_kind="tool",
            target_name="files/shape.jq",
            owner="deployment",
            visibility="private",
            enabled=True,
            shared_with=None,
            **expressions,
        )

    shape, other = TemplatedText(id="files/shape.jq"), TemplatedText(id="files/other.jq")
    routes = {
        "zeta-route": _route("zeta-route", start_expr=shape, reply_expr=shape),
        "beta-route": _route("beta-route", start_expr=other),
        "alpha-route": _route("alpha-route", reply_expr=shape),
        "plain-route": _route("plain-route"),
    }

    async def _list() -> tuple[dict[str, ApiConversationRoute], int]:
        return routes, 0

    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: SimpleNamespace(list_routes=_list))
    answer = await tool_referees._conversation_route_file_referee(frozenset({"files/shape.jq", "files/unused.jq"}))
    assert set(answer) == {"files/shape.jq"}
    assert [(holder.name, holder.locator["site"]) for holder in answer["files/shape.jq"]] == [
        ("alpha-route", "reply_expr"),
        ("zeta-route", "start_expr"),
        ("zeta-route", "reply_expr"),
    ]
    assert {holder.owned_kind for holder in answer["files/shape.jq"]} == {"routes"}


# -- platform referees: the agent and the session a record targets ------------


@pytest.mark.parametrize("target_kind", ["agent", "session"])
async def test_a_schedule_a_hook_and_a_route_hold_the_target_of_the_kind_asked_alone(monkeypatch, target_kind) -> None:
    import tai42_skeleton.hooks.cache as hooks_cache
    import tai42_skeleton.operations.schedules as schedules_mod

    targets = [("tool", "relay"), ("agent", "relay"), ("session", "relay"), (target_kind, "other")]

    async def fake_export() -> list[ScheduleRecord]:
        return [
            _record(f"{kind}-{name}", name).model_copy(update={"target_kind": kind, "kwargs": {}})
            for kind, name in targets
        ]

    async def fake_list_hooks() -> dict[str, object]:
        return {
            f"{kind}-{name}": SimpleNamespace(name=f"{kind}-{name}", target_kind=kind, target_name=name, tool_kwargs={})
            for kind, name in targets
        }

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", fake_export)
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=fake_list_hooks))
    _stored_routes(
        monkeypatch,
        *(SimpleNamespace(route_name=f"{kind}-{name}", target_kind=kind, target_name=name) for kind, name in targets),
    )
    asked = frozenset({"relay", "unused"})
    holder = f"{target_kind}-relay"
    assert await getattr(tool_referees, f"_schedule_{target_kind}_referee")(asked) == {
        "relay": [
            ReferenceHolder(
                kind="schedule",
                tag="schedules",
                name=holder,
                summary=f"schedule {holder!r} fires 'relay'",
                owned_kind="schedules",
            )
        ]
    }
    assert await getattr(tool_referees, f"_hook_{target_kind}_referee")(asked) == {
        "relay": [
            ReferenceHolder(
                kind="hook",
                tag="hooks",
                name=holder,
                summary=f"hook {holder!r} targets 'relay'",
                owned_kind="hooks",
            )
        ]
    }
    assert await getattr(tool_referees, f"_conversation_route_{target_kind}_referee")(asked) == {
        "relay": [
            ReferenceHolder(
                kind="conversation route",
                tag="conversations",
                name=holder,
                summary=f"conversation route {holder!r} targets 'relay'",
                owned_kind="routes",
            )
        ]
    }


# -- platform referee: parked interactions -----------------------------------


def _park(store: InteractionStore, *, iid: str, gid: str, continuation_tool: str, expiry_at: datetime):
    now = datetime.now(UTC)
    return InteractionRequest(
        interaction_id=iid,
        group_id=gid,
        question="proceed?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=now,
        timeout_at=expiry_at,
        mode="async",
        continuation_tool=continuation_tool,
        continuation_identity="svc-key",
        expiry_at=expiry_at,
    )


async def test_parked_referee_walks_full_index_beyond_list_pending_cap(fake_redis, monkeypatch) -> None:
    """A park resuming into the renamed tool must block even when it sits BEYOND the
    ``list_pending`` default cap: seed ``_PENDING_LIST_DEFAULT_LIMIT`` filler parks at the
    soonest deadlines and the ONE target park at the latest, so a capped scan would list
    only the filler and miss the target. The referee walks the whole ``pending:expiry``
    index and finds it; ``list_pending`` (capped, and omitting ``continuation_tool``)
    demonstrably does not."""
    configure_interactions_store(monkeypatch)
    reset_all_settings()

    store = InteractionStore("interactions:")
    now = datetime.now(UTC)
    # Filler parks at the soonest deadlines (ranks 0..cap-1), none naming the tool.
    for i in range(_PENDING_LIST_DEFAULT_LIMIT):
        await store.add(
            fake_redis,
            _park(
                store,
                iid=f"filler-{i}",
                gid=f"g-{i}",
                continuation_tool="other_tool",
                expiry_at=now + timedelta(minutes=1 + i),
            ),
            idle_ttl=86400,
        )
    # The target park at the LATEST deadline — rank == cap, one past the ceiling.
    target_expiry = now + timedelta(days=365)
    await store.add(
        fake_redis,
        _park(store, iid="target", gid="g-target", continuation_tool="echo", expiry_at=target_expiry),
        idle_ttl=86400,
    )

    # The capped audit misses the target (it is one rank past the ceiling).
    items, _ = await store.list_pending(fake_redis, now=now, readable=_every_park)
    listed = {item["interaction_id"] for item in items}
    assert "target" not in listed
    assert len(listed) == _PENDING_LIST_DEFAULT_LIMIT

    # The full walk sees every park's continuation, including the beyond-cap target.
    tools = await store.parked_continuation_tools(fake_redis)
    assert len(tools) == _PENDING_LIST_DEFAULT_LIMIT + 1
    assert "echo" in tools

    # The referee, reading through the store's client seam, blocks on the target park.
    import tai42_kit.clients as kit_clients

    monkeypatch.setattr(kit_clients, "client_ctx", client_ctx_yielding(fake_redis))
    holders = await _ask(tool_referees._parked_interaction_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="parked interactions",
            tag="interactions",
            name="echo",
            locator={"count": 1},
            summary="1 parked interaction park resuming into 'echo'",
        )
    ]
    # A name no park resumes into draws no objection.
    assert await _ask(tool_referees._parked_interaction_referee, "alerts") == []


async def test_parked_referee_blocks_on_answered_continuation_awaiting_redelivery(fake_redis, monkeypatch) -> None:
    """An ANSWERED (or expired) park is removed from ``pending:expiry`` and lives only in
    the durable ``continuation:due`` outbox the reaper still re-fires as
    ``run_tool(<tool>)``. That tool is a live holder a walk of ``pending:expiry`` alone
    misses, so a rename landing between answer and redelivery would strand the continuation.
    Seed the outbox record alone (NO ``pending:expiry`` membership) and prove the referee,
    unioning both indices, blocks the rename."""
    configure_interactions_store(monkeypatch)
    reset_all_settings()

    store = InteractionStore("interactions:")
    # The post-answer, pre-redelivery state: a continuation-due record (tool="echo") and
    # its index member, with nothing in pending:expiry.
    await fake_redis.hset(
        store.continuation_due_key("answered-1"),
        mapping={
            "tool": "echo",
            "identity": "svc-key",
            "fingerprint": "",
            "answer": '"ok"',
            "answered_by": "alice",
            "attempts": "0",
        },
    )
    await fake_redis.zadd(store.continuation_due_index_key, {"answered-1": 0})

    # The pending-only walk sees nothing; the outbox walk surfaces the answered tool.
    assert await store.parked_continuation_tools(fake_redis) == []
    assert await store.continuation_due_tools(fake_redis) == ["echo"]

    import tai42_kit.clients as kit_clients

    monkeypatch.setattr(kit_clients, "client_ctx", client_ctx_yielding(fake_redis))
    holders = await _ask(tool_referees._parked_interaction_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="answered continuations",
            tag="interactions",
            name="echo",
            locator={"count": 1},
            summary="1 answered continuation awaiting redelivery into 'echo'",
        )
    ]
    # A name no continuation resumes into draws no objection.
    assert await _ask(tool_referees._parked_interaction_referee, "alerts") == []


async def test_continuation_due_tools_raises_on_torn_record(fake_redis, monkeypatch) -> None:
    """A continuation-due member whose record hash TTL-expired is genuinely gone and is
    skipped; a PRESENT record missing its ``tool`` field is torn and raises loudly — never
    a silent drop that would let a stranding rename through."""
    configure_interactions_store(monkeypatch)
    reset_all_settings()

    store = InteractionStore("interactions:")
    # A member with no backing record hash (TTL-expired) — skipped, not raised.
    await fake_redis.zadd(store.continuation_due_index_key, {"gone-1": 0})
    assert await store.continuation_due_tools(fake_redis) == []

    # A present-but-torn record (no 'tool' field) — raises.
    await fake_redis.hset(store.continuation_due_key("torn-1"), mapping={"identity": "svc-key", "attempts": "0"})
    await fake_redis.zadd(store.continuation_due_index_key, {"torn-1": 0})
    with pytest.raises(RuntimeError, match="no 'tool' field"):
        await store.continuation_due_tools(fake_redis)


async def test_parked_referee_feature_off_is_empty(monkeypatch) -> None:
    monkeypatch.delenv("INTERACTIONS_REDIS_URL", raising=False)
    monkeypatch.delenv("TAI_DEFAULT_REDIS_URL", raising=False)
    reset_all_settings()
    assert await _ask(tool_referees._parked_interaction_referee, "echo") == []


# -- states referee ----------------------------------------------------------


def _outstanding(monkeypatch, rows: list[tuple[int, str]]) -> list[list[str]]:
    """Patch the store's outstanding-save read: ``rows`` sit under ``tool/echo``; records each ask's target keys."""
    import tai42_skeleton.states.store as states_store
    from tai42_skeleton.states.outbox.keys import target_key

    asked: list[list[str]] = []
    echo = target_key("tool", "echo")

    async def _read(self, targets: list[str]) -> list[tuple[int, str, list[str], list[str]]]:
        asked.append(list(targets))
        return [(row_id, status, ["k"], [echo]) for row_id, status in rows] if echo in targets else []

    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_outstanding_on_targets", _read)
    return asked


@pytest.fixture(autouse=True)
def waiting_calls(monkeypatch) -> dict[str, Any]:
    """The store's read of the deferred calls still to run: its ``rows``, none unless a test gives some, and each
    ask's names."""
    import tai42_skeleton.states.store as states_store

    served: dict[str, Any] = {"rows": [], "asked": []}

    async def _read(self, tools: list[str]) -> list[tuple[int, str, str]]:
        served["asked"].append(list(tools))
        return [row for row in served["rows"] if row[2] in tools]

    monkeypatch.setattr(states_store.PostgresStatesStore, "outbox_calls_waiting_on", _read)
    return served


def _counts(monkeypatch, counts: dict[str, int]) -> list[list[str]]:
    """Patch the store's record count: ``counts`` per ``tool`` target name; records each ask's names."""
    import tai42_skeleton.states.store as states_store

    asked: list[list[str]] = []

    async def _count(self, target_kind: str, target_names: list[str]) -> dict[str, int]:
        assert target_kind == "tool"
        asked.append(list(target_names))
        return {name: counts[name] for name in target_names if name in counts}

    monkeypatch.setattr(states_store.PostgresStatesStore, "count_records_for_targets", _count)
    return asked


async def test_states_referee_blocks_on_records_under_the_tool_target(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [])
    _counts(monkeypatch, {"echo": 3})
    holders = await _ask(tool_referees._states_referee, "echo")
    assert holders == [
        ReferenceHolder(
            kind="state records",
            tag="states",
            name="echo",
            locator={"count": 3},
            summary="3 state records under target tool/echo",
        )
    ]
    assert await _ask(tool_referees._states_referee, "other") == []


async def test_states_referee_names_a_save_held_for_a_reply_awaiting_or_parked(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [(5, "awaiting_outcome"), (6, "parked")])
    _counts(monkeypatch, {})
    holders = await _ask(tool_referees._states_referee, "echo")
    assert [(holder.name, holder.locator, holder.summary) for holder in holders] == [
        (
            "5",
            {"status": "awaiting_outcome"},
            "pending state save 5 holds up work under target tool/echo until its reply's outcome is known",
        ),
        (
            "6",
            {"status": "parked"},
            "pending state save 6 under target tool/echo holds writes of a parked turn until the turn sends its "
            "reply; an operator may discard it",
        ),
    ]


async def test_states_referee_names_a_save_whose_deferred_call_of_the_tool_has_not_run(
    monkeypatch, waiting_calls
) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [(4, "failed")])
    _counts(monkeypatch, {})
    waiting_calls["rows"] = [(4, "failed", "echo"), (9, "parked", "echo"), (9, "parked", "alerts")]
    answer = await tool_referees._states_referee(frozenset({"echo", "alerts"}))
    assert _summaries(answer) == {
        "alerts": [
            ("pending state save 9 (parked) has yet to run its deferred call of 'alerts'", {"status": "parked"})
        ],
        "echo": [
            (
                "failed pending state save 4 holds up work under target tool/echo; "
                "an operator must retry or discard it",
                {"status": "failed"},
            ),
            ("pending state save 4 (failed) has yet to run its deferred call of 'echo'", {"status": "failed"}),
            ("pending state save 9 (parked) has yet to run its deferred call of 'echo'", {"status": "parked"}),
        ],
    }


async def test_states_referee_reads_every_asked_name_in_three_statements(monkeypatch, waiting_calls) -> None:
    import tai42_skeleton.states.db as states_db
    from tai42_skeleton.states.outbox.keys import target_key

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    outstanding_asks = _outstanding(monkeypatch, [(4, "pending")])
    count_asks = _counts(monkeypatch, {"alerts": 2})
    answer = await tool_referees._states_referee(frozenset({"echo", "alerts", "other"}))
    assert {name: [holder.summary for holder in holders] for name, holders in answer.items()} == {
        "alerts": ["2 state records under target tool/alerts"],
        "echo": ["pending state save 4 under target tool/echo is not applied yet"],
    }
    assert outstanding_asks == [[target_key("tool", name) for name in ("alerts", "echo", "other")]]
    assert waiting_calls["asked"] == [["alerts", "echo", "other"]]
    assert count_asks == [["alerts", "echo", "other"]]


async def test_states_referee_names_each_outstanding_save_and_applies_none(monkeypatch) -> None:
    """Each outstanding save under the target is a ``pending save`` holder worded by its status; the
    referee only reads, so nothing is drained or applied."""
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [(4, "failed"), (7, "pending"), (9, "calls"), (12, "running")])
    _counts(monkeypatch, {})

    async def _no_drain(*_args: object) -> None:
        raise AssertionError("a referee never drains pending saves")

    monkeypatch.setattr(instance, "_app", SimpleNamespace(states=SimpleNamespace(drain_saves_for_erase=_no_drain)))
    holders = await _ask(tool_referees._states_referee, "echo")
    assert [(holder.kind, holder.name, holder.locator) for holder in holders] == [
        ("pending save", "4", {"status": "failed"}),
        ("pending save", "7", {"status": "pending"}),
        ("pending save", "9", {"status": "calls"}),
        ("pending save", "12", {"status": "running"}),
    ]
    assert [holder.summary for holder in holders] == [
        "failed pending state save 4 holds up work under target tool/echo; an operator must retry or discard it",
        "pending state save 7 under target tool/echo is not applied yet",
        "pending state save 9 under target tool/echo is still running its deferred calls",
        "pending state save 12 under target tool/echo is still running its deferred calls",
    ]


async def test_states_referee_raises_on_an_unknown_save_status(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [(5, "mystery")])
    _counts(monkeypatch, {})
    with pytest.raises(ValueError, match="unknown status 'mystery'"):
        await _ask(tool_referees._states_referee, "echo")


async def test_states_referee_singular_record_wording(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    _outstanding(monkeypatch, [])
    _counts(monkeypatch, {"echo": 1})
    holders = await _ask(tool_referees._states_referee, "echo")
    assert [holder.summary for holder in holders] == ["1 state record under target tool/echo"]


async def test_states_referee_feature_off_is_empty(monkeypatch) -> None:
    import tai42_skeleton.states.db as states_db

    monkeypatch.setattr(states_db, "states_store_configured", lambda: False)
    assert await _ask(tool_referees._states_referee, "echo") == []


# -- platform referees: connections ------------------------------------------


@pytest.fixture
def connection_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, dict[str, int]]]:
    """The connections of each connector by owner, over the custom connector ``relay_0a1b2c3d``, alice's."""
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", "x")
    reset_all_settings()
    held: dict[str, dict[str, int]] = {}

    async def counts(_store: RedisPgConnectorTokenStore, connector_ids: Sequence[str]) -> dict[str, dict[str, int]]:
        return {each: held[each] for each in connector_ids if each in held}

    async def ownership() -> list[tuple[str, CustomConnectorRecord]]:
        return [(RELAY, custom_record())]

    async def live(_store: RedisPgConnectorTokenStore) -> list[StoredConnection]:
        return [
            stored(SHARED, owner="alice", visibility="shared"),
            stored(PRIVATE, owner="alice"),
            stored(REVOKED, owner="alice", visibility="shared", single=None, state="revoked"),
            stored(GONE, owner="alice", visibility="shared", connector_id="gone"),
        ]

    monkeypatch.setattr(custom_store, "custom_connectors_ownership", ownership)
    monkeypatch.setattr(RedisPgConnectorTokenStore, "standing_counts", counts)
    monkeypatch.setattr(RedisPgConnectorTokenStore, "live_connections", live)
    with registry.registrations_fresh():
        account = make_oauth_descriptor().model_copy(update={"noun": ConnectorNoun(one="account", many="accounts")})
        registry.register_connector(installed(account))
        yield held
    reset_all_settings()


@pytest.mark.parametrize(
    ("by_owner", "summaries"),
    [
        ({"alice": 1, "bob": 2, "carol": 1}, ["3 connections of others"]),
        ({"bob": 1}, ["1 connection of others"]),
        ({"alice": 4}, []),
        ({}, []),
    ],
)
async def test_a_connector_is_held_by_the_connections_of_others(
    connection_store: dict[str, dict[str, int]], by_owner: dict[str, int], summaries: list[str]
) -> None:
    connection_store[RELAY] = by_owner
    holders = await _ask(tool_referees._connector_connections_referee, RELAY)
    assert [holder.summary for holder in holders] == summaries
    assert all((holder.kind, holder.tag, holder.name) == ("connection", "connections", RELAY) for holder in holders)


@pytest.mark.usefixtures("connection_store")
async def test_a_shared_connection_is_held_by_whoever_goes_on_with_it() -> None:
    answer = await tool_referees._shared_connection_referee(frozenset({SHARED, PRIVATE, REVOKED, GONE, ABSENT}))
    assert {name: [holder.summary for holder in holders] for name, holders in answer.items()} == {
        SHARED: ["everyone without another account, and whoever names it"],
        GONE: ["everyone without another connection, and whoever names it"],
    }


async def test_with_no_database_no_connection_holds_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tai42_kit.db.component_store_configured", lambda _component: False)
    assert await _ask(tool_referees._connector_connections_referee, RELAY) == []
    assert await _ask(tool_referees._shared_connection_referee, SHARED) == []


# -- platform referees: sandbox profiles ---------------------------------------


async def test_a_profile_is_held_by_each_agent_whose_active_version_names_it(monkeypatch, versioning_pg) -> None:
    profiles = {"writer": "lab", "assistant": "lab", "reader": "small", "other": "unasked", "plain": None}

    async def active(_store: AgentTemplateStore) -> dict[str, tuple[int, AgentTemplateBody]]:
        return {
            name: (2, AgentTemplateBody(kind="probe", instructions="i", sandbox_profile=profile))
            for name, profile in profiles.items()
        }

    monkeypatch.setattr(AgentTemplateStore, "list_active", active)
    answer = await tool_referees._agent_profile_referee(frozenset({"lab", "small", "default"}))
    assert {name: [holder.name for holder in holders] for name, holders in answer.items()} == {
        "lab": ["assistant", "writer"],
        "small": ["reader"],
    }
    assert answer["small"] == [
        ReferenceHolder(
            kind="agent",
            tag="agents",
            name="reader",
            summary="agent 'reader' runs under sandbox profile 'small'",
            owned_kind="agents",
        )
    ]


async def test_a_profile_is_held_by_each_custom_connector_naming_it(monkeypatch) -> None:
    async def connectors() -> list[CustomConnectorRecord]:
        return [
            custom_record(sandbox_profile="lab"),
            custom_record(connector_id="other_0a1b2c3d", name="other", sandbox_profile="unasked"),
            custom_record(connector_id="plain_0a1b2c3d", name="plain"),
        ]

    monkeypatch.setattr(custom_store, "list_custom_connectors", connectors)
    assert await tool_referees._connector_profile_referee(frozenset({"lab", "default"})) == {
        "lab": [
            ReferenceHolder(
                kind="connector",
                tag="connectors",
                name=RELAY,
                summary="connector 'Relay' runs under sandbox profile 'lab'",
                owned_kind="connectors",
            )
        ]
    }


async def test_with_no_database_nothing_holds_a_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tai42_kit.db.component_store_configured", lambda _component: False)
    monkeypatch.setattr(custom_store, "component_store_configured", lambda _component: False)
    assert await _ask(tool_referees._agent_profile_referee, "lab") == []
    assert await _ask(tool_referees._connector_profile_referee, "lab") == []


# -- platform referees: variables -----------------------------------------------


@pytest.fixture
def reading_type(monkeypatch: pytest.MonkeyPatch) -> str:
    """The id of a type registered with two fields of variables."""
    monkeypatch.setattr(contract_types, "_CONNECTOR_TYPES", dict(contract_types._CONNECTOR_TYPES))
    fields = tuple(
        DefinitionField(field=field, label=field, kind="variables", required=False) for field in ("values", "more")
    )
    register_connector_type(MCP_COMMAND.model_copy(update={"id": "toolbox", "definition": fields}))
    return "toolbox"


async def test_a_variable_is_held_by_each_custom_connector_reading_it(
    monkeypatch: pytest.MonkeyPatch, reading_type: str
) -> None:
    def reading(name: str, **definition: list[str]) -> CustomConnectorRecord:
        return custom_record(
            connector_id=f"{name}_0a1b2c3d",
            name=name,
            display_name=name.title(),
            type=reading_type,
            definition=definition,
        )

    async def connectors() -> list[CustomConnectorRecord]:
        return [
            reading("echo", values=["REGION", "TOKEN"], more=["REGION"]),
            reading("other", values=["UNASKED"]),
            reading("plain"),
            reading("relay", more=["REGION"]),
            custom_record(
                connector_id="server_0a1b2c3d", name="server", definition={"command": "uvx", "args": ["REGION"]}
            ),
        ]

    monkeypatch.setattr(custom_store, "list_custom_connectors", connectors)
    answer = await tool_referees._connector_variable_referee(frozenset({"REGION", "TOKEN", "UNNAMED"}))
    assert {name: [(holder.name, holder.summary) for holder in holders] for name, holders in answer.items()} == {
        "REGION": [
            ("echo_0a1b2c3d", "connector 'Echo' reads variable 'REGION'"),
            ("relay_0a1b2c3d", "connector 'Relay' reads variable 'REGION'"),
        ],
        "TOKEN": [("echo_0a1b2c3d", "connector 'Echo' reads variable 'TOKEN'")],
    }
    assert {(holder.kind, holder.tag, holder.owned_kind) for holders in answer.values() for holder in holders} == {
        ("connector", "connectors", "connectors")
    }


async def test_with_no_database_nothing_holds_a_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(custom_store, "component_store_configured", lambda _component: False)
    assert await _ask(tool_referees._connector_variable_referee, "REGION") == []


def test_the_platform_arms_each_referee_on_the_seams_of_the_kind_it_answers() -> None:
    instance.app._rename_referee_registry.reset()
    instance.app._delete_referee_registry.reset()
    with tai42_app.bound(instance.app):
        tool_referees.register_platform_tool_referees()
        tools = [
            tool_referees._schedule_referee,
            tool_referees._hook_referee,
            tool_referees._conversation_route_referee,
            tool_referees._conversation_config_referee,
            tool_referees._agent_referee,
            tool_referees._sub_mcp_referee,
            tool_referees._parked_interaction_referee,
            tool_referees._states_referee,
        ]
        assert instance.app.tools.rename_referees() == tools
        assert instance.app.tools.delete_referees() == tools
        assert instance.app.tools.delete_referees("agents") == [
            tool_referees._schedule_agent_referee,
            tool_referees._hook_agent_referee,
            tool_referees._conversation_route_agent_referee,
        ]
        assert instance.app.tools.delete_referees("sessions") == [
            tool_referees._schedule_session_referee,
            tool_referees._hook_session_referee,
            tool_referees._conversation_route_session_referee,
        ]
        assert instance.app.tools.delete_referees("files") == [tool_referees._conversation_route_file_referee]
        assert instance.app.tools.delete_referees("connectors") == [tool_referees._connector_connections_referee]
        assert instance.app.tools.delete_referees("connections") == [tool_referees._shared_connection_referee]
        assert instance.app.tools.delete_referees("sandbox-profiles") == [
            tool_referees._agent_profile_referee,
            tool_referees._connector_profile_referee,
        ]
        assert instance.app.tools.delete_referees("variables") == [tool_referees._connector_variable_referee]
