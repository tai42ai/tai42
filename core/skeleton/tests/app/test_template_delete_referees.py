"""The platform's template-delete referees: every id the stored rows name, one holder per row and site."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.backend import CrontabCadence, ScheduleOwnership
from tai42_contract.backend.scheduling import ScheduleRecord
from tai42_contract.conversations import ApiConversationRoute
from tai42_contract.conversations.targets import TargetConversationConfig
from tai42_contract.hooks import HookParams
from tai42_contract.presets import PresetBody
from tai42_contract.sessions import AgentTemplateBody, StoredFolder
from tai42_contract.states import StateAttach, StateBinding, StateDeclaration, StateTemplateDocument
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ReferenceHolder

import tai42_skeleton.access_control.roles as roles_module
import tai42_skeleton.access_control.store as ac_store_module
import tai42_skeleton.conversations.cache as conversations_cache
import tai42_skeleton.hooks.cache as hooks_cache
import tai42_skeleton.operations.schedules as schedules_ops
import tai42_skeleton.states.db as states_db
from tai42_skeleton.app import instance, template_delete_referees
from tai42_skeleton.app.template_delete_referees import PLATFORM_TEMPLATE_DELETE_REFEREES, agent_holders_of
from tai42_skeleton.operations import NotSupportedError
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.template_door import template_door
from tai42_skeleton.sessions.template_store import AgentTemplateStore
from tai42_skeleton.template import HolderUnreadableError, StoredObjectHeldError
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.holder_kinds import HolderKind

from .._deployment_settings import turn_default_database_on
from .._fakes.caller_reach import CALLER, bound_caller
from .._fakes.owned_records import FixtureRecord, registered_records
from .._fakes.stored_agents import serve_stored_agents
from .._fakes.stored_settings import serve_stored_settings
from .._fakes.templated_setting import HANDLER_ENV, PROMPT_ENV, SHAPE_ENV, prompted_settings_registered
from .._process_app import run_in_app_context
from ..access_control.conftest import FakeAccessControlPg, install_access_control_pg
from ..template._manager_fixtures import _InMemoryStorage, _manager

_BY_ID = TemplatedText(id="jq/gate")
_INLINE = TemplatedText(content=".a")

_MANIFEST = {
    "extensions_modules": ["tests.presets._ext_fixtures"],
    "tools": [
        {"title": "fx", "module": "tests.presets._fixtures", "include": ["echo"], "extensions": {"echo": [["jqpass"]]}}
    ],
}


_SLOTS_MANIFEST = {
    "tools": [{"title": "slots", "module": "tests.tools._template_slot_fixtures", "include": ["render_items"]}],
}


def _holder(kind: HolderKind, name: str, site: str, template: str = "jq/gate", **locator: Any) -> ReferenceHolder:
    return kind.holder(
        name=name,
        locator={"template": template, "site": site, **locator},
        summary=f"{kind.kind} {name!r} names {template!r} at {site}",
    )


async def _boom(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("store read failed")


async def _never(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("a referee whose feature is off reads no store")


def _binding(subject_expr: TemplatedText) -> StateBinding:
    return StateBinding(states=[StateAttach(state="status", subject_expr=subject_expr)])


def test_the_platform_referees_are_the_ten_stored_shapes_in_order() -> None:
    assert [referee.__name__ for referee in PLATFORM_TEMPLATE_DELETE_REFEREES] == [
        "_preset_referee",
        "_hook_referee",
        "_schedule_referee",
        "_conversation_route_referee",
        "_conversation_config_referee",
        "_state_declaration_referee",
        "_state_template_referee",
        "_access_control_referee",
        "_role_referee",
        "_settings_referee",
    ]


# -- preset ------------------------------------------------------------------------------------


@pytest.fixture
def presets(monkeypatch: pytest.MonkeyPatch) -> dict[str, PresetBody]:
    rows: dict[str, PresetBody] = {}

    async def _bodies(_facet: Any) -> dict[str, PresetBody]:
        return rows

    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
    monkeypatch.setattr(type(instance.app._presets_facet), "list_active_bodies", _bodies)
    return rows


def test_the_preset_referee_answers_a_schema_id_a_fixed_kwargs_id_and_a_binding_slot(presets) -> None:
    async def body() -> None:
        presets["p"] = PresetBody(
            base_tool="echo_jqpass",
            description="Gate by id.",
            output_schema=_BY_ID,
            fixed_kwargs={"jq_expression": {"id": "jq/gate"}},
            state_binding=_binding(_BY_ID),
        )
        presets["q"] = PresetBody(
            base_tool="echo_jqpass",
            description="Gate inline.",
            output_schema=_INLINE,
            fixed_kwargs={"jq_expression": {"content": ".a"}},
            state_binding=_binding(_INLINE),
        )
        assert await template_delete_referees._preset_referee() == {
            "jq/gate": [
                _holder(holder_kinds.PRESET, "p", "output_schema"),
                _holder(holder_kinds.PRESET, "p", "jq_expression"),
                _holder(holder_kinds.PRESET, "p", "states[0].subject_expr"),
            ]
        }

    run_in_app_context(_MANIFEST, body)


def test_the_preset_referee_answers_the_file_each_schema_and_each_map_names(presets) -> None:
    async def body() -> None:
        presets["p"] = PresetBody(
            base_tool="echo",
            description="Every text by id.",
            output_schema=TemplatedText(id="schemas/out"),
            input_schema=TemplatedText(id="schemas/in"),
            input_map=TemplatedText(id="maps/in"),
            output_map=TemplatedText(content="{% include 'maps/out' %}"),
        )
        presets["q"] = PresetBody(
            base_tool="echo", description="Inline maps.", input_schema={"type": "object"}, input_map=".", output_map="."
        )
        assert await template_delete_referees._preset_referee() == {
            template: [_holder(holder_kinds.PRESET, "p", site, template)]
            for template, site in (
                ("schemas/out", "output_schema"),
                ("schemas/in", "input_schema"),
                ("maps/in", "input_map"),
                ("maps/out", "output_map"),
            )
        }

    run_in_app_context(_MANIFEST, body)


def test_the_preset_referee_answers_an_optional_file_of_a_schema_and_none_of_a_map(presets) -> None:
    async def body() -> None:
        optional = TemplatedText(content="{% include 'parts/x' ignore missing %}.")
        required = TemplatedText(content="{% include 'parts/x' ignore missing %}{% include 'parts/x' %}")
        presets["p"] = PresetBody(base_tool="echo", description="d", output_schema=optional, output_map=optional)
        presets["q"] = PresetBody(
            base_tool="echo", description="d", input_schema={"type": "object"}, input_map=optional, output_map=required
        )
        assert await template_delete_referees._preset_referee() == {
            "parts/x": [
                _holder(holder_kinds.PRESET, "p", "output_schema", "parts/x"),
                _holder(holder_kinds.PRESET, "q", "output_map", "parts/x"),
            ]
        }

    run_in_app_context(_MANIFEST, body)


async def test_the_preset_referee_with_no_store_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: False)
    monkeypatch.setattr(type(instance.app._presets_facet), "list_active_bodies", _never)
    assert await template_delete_referees._preset_referee() == {}


async def test_the_preset_referee_propagates_a_store_fault(presets, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(instance.app._presets_facet), "list_active_bodies", _boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._preset_referee()


# -- hook --------------------------------------------------------------------------------------


def _hook(name: str, expr: TemplatedText) -> HookParams:
    return HookParams(
        owner="k-fire",
        name=name,
        topic="events",
        target_kind="tool",
        target_name="echo",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        condition=expr,
    )


async def test_the_hook_referee_answers_every_id_a_hook_names(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {"h": _hook("h", _BY_ID), "i": _hook("i", _INLINE), "j": _hook("j", TemplatedText(id="jq/other"))}
    manager = SimpleNamespace(list_hooks=lambda: _answer(rows))
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
    assert await template_delete_referees._hook_referee() == {
        "jq/gate": [_holder(holder_kinds.HOOK, "h", "condition")],
        "jq/other": [_holder(holder_kinds.HOOK, "j", "condition", "jq/other")],
    }


async def test_the_hook_referee_propagates_a_store_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=_boom))
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._hook_referee()


def test_the_hook_referee_reads_the_tool_arguments_at_the_site_the_walk_names(monkeypatch) -> None:
    async def body() -> None:
        hook = HookParams(
            owner="k-fire",
            name="h",
            topic="events",
            target_kind="tool",
            target_name="echo_jqpass",
            runs_as="k-fire",
            runs_as_fingerprint="fp-fire",
            tool_kwargs={"jq_expression": {"id": "jq/gate"}},
        )
        manager = SimpleNamespace(list_hooks=lambda: _answer({"h": hook}))
        monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: manager)
        assert await template_delete_referees._hook_referee() == {
            "jq/gate": [_holder(holder_kinds.HOOK, "h", "jq_expression")]
        }

    run_in_app_context(_MANIFEST, body)


async def _answer(value: Any) -> Any:
    return value


# -- schedule ----------------------------------------------------------------------------------


def _schedule(name: str, kwargs: dict[str, Any]) -> ScheduleRecord:
    return ScheduleRecord(
        name=name,
        target_kind="tool",
        target_name="echo",
        kwargs=kwargs,
        cadence=CrontabCadence(minute="0"),
        paused=False,
        ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
    )


async def test_the_schedule_referee_answers_the_schedule_naming_the_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    rows = [
        _schedule("s", {SCHEDULE_STATE_BINDING_ARG: _binding(_BY_ID).model_dump(mode="json")}),
        _schedule("t", {SCHEDULE_STATE_BINDING_ARG: _binding(_INLINE).model_dump(mode="json")}),
    ]
    monkeypatch.setattr(schedules_ops, "export_schedules_raw", lambda: _answer(rows))
    assert await template_delete_referees._schedule_referee() == {
        "jq/gate": [_holder(holder_kinds.SCHEDULE, "s", "states[0].subject_expr")]
    }


async def test_the_schedule_referee_with_no_backend_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _off() -> Any:
        raise NotSupportedError("no schedules backend")

    monkeypatch.setattr(schedules_ops, "export_schedules_raw", _off)
    assert await template_delete_referees._schedule_referee() == {}


async def test_the_schedule_referee_propagates_a_store_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedules_ops, "export_schedules_raw", _boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._schedule_referee()


# -- conversation route and config -------------------------------------------------------------


def _route(name: str, expr: TemplatedText) -> ApiConversationRoute:
    return ApiConversationRoute(
        owner="k-fire",
        route_name=name,
        door="api:conversations-messages",
        target_kind="tool",
        target_name="echo",
        runs_as="k-fire",
        callback_url="https://example.com/cb",
        runs_as_fingerprint="fp-fire",
        reply_expr=expr,
    )


def _conversations(monkeypatch: pytest.MonkeyPatch, **manager: Any) -> None:
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: SimpleNamespace(**manager))


async def test_the_route_referee_answers_the_route_naming_the_id(monkeypatch: pytest.MonkeyPatch) -> None:
    routes = {"r": _route("r", _BY_ID), "s": _route("s", _INLINE)}
    _conversations(monkeypatch, list_routes=lambda: _answer((routes, 0)))
    assert await template_delete_referees._conversation_route_referee() == {
        "jq/gate": [_holder(holder_kinds.CONVERSATION_ROUTE, "r", "reply_expr")]
    }


async def test_the_route_referee_with_no_backend_answers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _off() -> Any:
        raise NotSupportedError("no routes backend")

    _conversations(monkeypatch, list_routes=_off)
    assert await template_delete_referees._conversation_route_referee() == {}


async def test_the_route_referee_raises_on_a_fault_or_an_unreadable_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _conversations(monkeypatch, list_routes=_boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._conversation_route_referee()
    _conversations(monkeypatch, list_routes=lambda: _answer(({}, 2)))
    with pytest.raises(RuntimeError, match="2 stored conversation route"):
        await template_delete_referees._conversation_route_referee()


def _config(name: str, expr: TemplatedText) -> TargetConversationConfig:
    return TargetConversationConfig(target_kind="tool", target_name=name, state_binding=_binding(expr))


async def test_the_config_referee_answers_the_config_naming_the_id(monkeypatch: pytest.MonkeyPatch) -> None:
    configs = {("tool", "echo"): _config("echo", _BY_ID), ("tool", "plain"): _config("plain", _INLINE)}
    store = SimpleNamespace(list=lambda: _answer((configs, 0)))
    _conversations(monkeypatch, durable=True, target_configs=store)
    assert await template_delete_referees._conversation_config_referee() == {
        "jq/gate": [_holder(holder_kinds.CONVERSATION_CONFIG, "echo", "states[0].subject_expr", target_kind="tool")]
    }


async def test_the_config_referee_with_no_durable_store_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _conversations(monkeypatch, durable=False, target_configs=SimpleNamespace(list=_never))
    assert await template_delete_referees._conversation_config_referee() == {}


async def test_the_config_referee_raises_on_a_fault_or_an_unreadable_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _conversations(monkeypatch, durable=True, target_configs=SimpleNamespace(list=_boom))
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._conversation_config_referee()
    _conversations(monkeypatch, durable=True, target_configs=SimpleNamespace(list=lambda: _answer(({}, 1))))
    with pytest.raises(RuntimeError, match="1 stored conversation config"):
        await template_delete_referees._conversation_config_referee()


# -- state declaration and state template ------------------------------------------------------


def _states(monkeypatch: pytest.MonkeyPatch, *, configured: bool = True, **service: Any) -> None:
    monkeypatch.setattr(states_db, "states_store_configured", lambda: configured)
    monkeypatch.setattr(instance.app._serving_core, "_states_service", SimpleNamespace(**service))


def _declaration(name: str, schema: TemplatedText) -> StateDeclaration:
    return StateDeclaration(name=name, schema=schema, subject_kinds=["person"], default_subject_kind="person")


async def test_the_declaration_referee_answers_the_declaration_naming_the_id(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_declaration("status", _BY_ID), _declaration("plain", _INLINE)]
    _states(monkeypatch, list_declarations=lambda: _answer(rows))
    assert await template_delete_referees._state_declaration_referee() == {
        "jq/gate": [_holder(holder_kinds.STATE_DECLARATION, "status", "schema")]
    }


async def test_the_declaration_referee_with_no_store_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _states(monkeypatch, configured=False, list_declarations=_never)
    assert await template_delete_referees._state_declaration_referee() == {}


async def test_the_declaration_referee_propagates_a_store_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    _states(monkeypatch, list_declarations=_boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._state_declaration_referee()


async def test_the_state_template_referee_answers_the_template_naming_the_id(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [StateTemplateDocument(name="t", schema=_BY_ID), StateTemplateDocument(name="u", schema=_INLINE)]
    _states(monkeypatch, list_templates=lambda: _answer(rows))
    assert await template_delete_referees._state_template_referee() == {
        "jq/gate": [_holder(holder_kinds.STATE_TEMPLATE, "t", "schema")]
    }


async def test_the_state_template_referee_with_no_store_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _states(monkeypatch, configured=False, list_templates=_never)
    assert await template_delete_referees._state_template_referee() == {}


async def test_the_state_template_referee_propagates_a_store_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    _states(monkeypatch, list_templates=_boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._state_template_referee()


# -- access control and roles ------------------------------------------------------------------


def _policies(monkeypatch: pytest.MonkeyPatch, *, configured: bool = True, rows: Any = None) -> None:
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: configured)
    reader = rows if callable(rows) else (lambda: _answer(rows))
    store = SimpleNamespace(list_conditioned_policies=reader)
    monkeypatch.setattr(ac_store_module, "access_control_store", lambda: store)


async def test_the_access_control_referee_answers_an_api_key_and_a_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    minted = {"condition": {"id": "jq/gate"}, "policy_data": {KEY_FINGERPRINT_CLAIM: "fp"}}
    principal = {"condition": {"id": "jq/gate"}, "policy_data": {}}
    inline = {"condition": {"content": ".a"}, "policy_data": {}}
    _policies(monkeypatch, rows=[("alice", principal), ("key-1", minted), ("bob", inline)])
    assert await template_delete_referees._access_control_referee() == {
        "jq/gate": [
            _holder(holder_kinds.PRINCIPAL, "alice", "condition"),
            _holder(holder_kinds.API_KEY, "key-1", "condition"),
        ]
    }


async def test_the_access_control_referee_answers_a_file_an_inline_condition_includes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg = install_access_control_pg(monkeypatch, FakeAccessControlPg())
    turn_default_database_on(monkeypatch)
    inline = {"id": None, "content": "{% include 'jq/gate' %}", "kwargs": {}}
    pg.add_policy("alice", scopes=["*"], condition=inline)
    pg.add_policy("bob", scopes=["*"])
    pg.add_policy("key-1", scopes=["*"], condition=inline, policy_data={KEY_FINGERPRINT_CLAIM: "fp"})
    assert await template_delete_referees._access_control_referee() == {
        "jq/gate": [
            _holder(holder_kinds.PRINCIPAL, "alice", "condition"),
            _holder(holder_kinds.API_KEY, "key-1", "condition"),
        ]
    }


async def test_the_access_control_referee_with_no_store_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _policies(monkeypatch, configured=False, rows=_never)
    assert await template_delete_referees._access_control_referee() == {}


async def test_the_access_control_referee_propagates_a_store_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    _policies(monkeypatch, rows=_boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._access_control_referee()


async def _refused_template_delete(monkeypatch: pytest.MonkeyPatch) -> ConflictError:
    minted = {"condition": {"id": "jq/gate"}, "policy_data": {KEY_FINGERPRINT_CLAIM: "fp"}}
    principal = {"condition": {"id": "jq/gate"}, "policy_data": {}}
    _policies(monkeypatch, rows=[("alice", principal), ("key-1", minted), ("bob", principal)])
    manager, _store = _manager({"jq/gate": "x"}, held_templates=template_delete_referees._access_control_referee)
    with pytest.raises(ConflictError) as refused:
        async with template_door():
            await manager.delete_object("jq/gate", standing=nullcontext())
    return refused.value


async def test_a_refused_template_delete_counts_identities_a_role_cannot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    with bound_caller(monkeypatch, {"states": "write"}):
        refused = await _refused_template_delete(monkeypatch)
    assert str(refused) == (
        "file jq/gate cannot be deleted — held by:\n"
        "- principal: 2 not readable with your role\n"
        "- api key: 1 not readable with your role\n"
        "ask someone with access to 'access-control' to remove those references first"
    )
    assert not any(user in repr(refused.extra) for user in ("alice", "bob", "key-1"))


async def test_a_refused_template_delete_names_the_identities_to_an_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    with bound_caller(monkeypatch, admin=True):
        refused = await _refused_template_delete(monkeypatch)
    assert str(refused) == (
        "file jq/gate cannot be deleted — held by:\n"
        "- principal 'alice' names 'jq/gate' at condition\n"
        "- api key 'key-1' names 'jq/gate' at condition\n"
        "- principal 'bob' names 'jq/gate' at condition\n"
        "remove those references first"
    )


def _roles(monkeypatch: pytest.MonkeyPatch, *, configured: bool = True, reader: Any) -> None:
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: configured)
    monkeypatch.setattr(roles_module, "role_store", lambda: SimpleNamespace(list_roles=reader))


async def test_the_role_referee_answers_the_role_naming_the_id(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"name": "viewer", "condition": {"id": "jq/gate"}}, {"name": "editor", "condition": {"content": ".a"}}]
    _roles(monkeypatch, reader=lambda: _answer(rows))
    assert await template_delete_referees._role_referee() == {
        "jq/gate": [_holder(holder_kinds.ROLE, "viewer", "condition")]
    }


async def test_the_role_referee_with_no_store_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _roles(monkeypatch, configured=False, reader=_never)
    assert await template_delete_referees._role_referee() == {}


async def test_the_role_referee_propagates_a_store_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    _roles(monkeypatch, reader=_boom)
    with pytest.raises(RuntimeError, match="store read failed"):
        await template_delete_referees._role_referee()


# -- setting -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"id": "jq/gate"}, [_holder(holder_kinds.SETTING, PROMPT_ENV, "prompt")]),
        ({"content": "{% include 'jq/gate' %}"}, [_holder(holder_kinds.SETTING, PROMPT_ENV, "prompt")]),
        ({"id": "other"}, []),
        (None, []),
        ({"content": "Summarize."}, []),
    ],
)
async def test_the_setting_referee_reads_every_templated_text_setting_the_store_holds_unapplied(
    monkeypatch: pytest.MonkeyPatch, value: Any, expected: list[ReferenceHolder]
) -> None:
    with prompted_settings_registered():
        serve_stored_settings(monkeypatch, {} if value is None else {PROMPT_ENV: json.dumps(value)})
        assert (await template_delete_referees._settings_referee()).get("jq/gate", []) == expected


async def test_the_setting_referee_names_a_templated_text_a_model_setting_holds_at_its_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with prompted_settings_registered():
        serve_stored_settings(monkeypatch, {SHAPE_ENV: json.dumps({"child": {"prompt": {"id": "jq/gate"}}})})
        assert (await template_delete_referees._settings_referee()).get("jq/gate", []) == [
            _holder(holder_kinds.SETTING, SHAPE_ENV, "shape > child.prompt")
        ]


def test_the_setting_referee_names_a_file_a_handler_setting_s_kwargs_name_at_the_nested_kwargs_site(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = {"tool": "render_items", "tool_kwargs": {"items": [{"content": "."}, {"id": "jq/gate"}]}}

    async def body() -> None:
        assert (await template_delete_referees._settings_referee()).get("jq/gate", []) == [
            _holder(holder_kinds.SETTING, HANDLER_ENV, "handler > tool_kwargs > items[1]")
        ]

    with prompted_settings_registered():
        serve_stored_settings(monkeypatch, {HANDLER_ENV: json.dumps(value)})
        run_in_app_context(_SLOTS_MANIFEST, body)


async def test_the_setting_referee_reads_a_setting_the_hosting_layer_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from .._deployment_env import recapture_deployment_env

    with prompted_settings_registered():
        monkeypatch.setenv(PROMPT_ENV, json.dumps({"id": "jq/gate"}))
        recapture_deployment_env()
        serve_stored_settings(monkeypatch, {})
        assert (await template_delete_referees._settings_referee()).get("jq/gate", []) == [
            _holder(holder_kinds.SETTING, PROMPT_ENV, "prompt")
        ]


async def test_the_setting_referee_propagates_a_malformed_value_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with prompted_settings_registered():
        serve_stored_settings(monkeypatch, {PROMPT_ENV: json.dumps({"id": "jq/gate", "content": ".a"})})
        with pytest.raises(ValueError, match=f"^setting {PROMPT_ENV} is not a valid value: "):
            await template_delete_referees._settings_referee()


# -- the files agents pin, held alone ----------------------------------------------------------

_PINNED = "notes/a.md"
_NEIGHBOUR = "notes/new.md"
_INCLUDED = "parts/mark.md"
_INSTALLED = ".tai42-skills/guide/1.0/SKILL.md"

_STORED = {_PINNED: '{% include "parts/mark.md" %}', _NEIGHBOUR: "n", _INCLUDED: "m", "docs/b.md": "b"}


def _folder(name: str, *files: str, **given: Any) -> StoredFolder:
    return StoredFolder(name=name, source=files[0].rpartition("/")[0], files=list(files), **given)


def _agent(*, skills: list[StoredFolder] | None = None, kind_folders: list[StoredFolder] | None = None) -> Any:
    return AgentTemplateBody(kind="probe", instructions="i", skills=skills or [], kind_folders=kind_folders or [])


def _agents(monkeypatch: pytest.MonkeyPatch, **bodies: AgentTemplateBody) -> list[None]:
    """Serve one active template per name; records each read of the store."""
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
    return serve_stored_agents(monkeypatch, bodies)


async def _delete(path: str) -> _InMemoryStorage:
    manager, store = _manager(dict(_STORED), held_alone=agent_holders_of)
    async with template_door():
        await manager.delete_object(path, standing=nullcontext())
    return store


async def test_a_file_an_agent_pins_is_refused_its_delete_naming_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    _agents(monkeypatch, helper=_agent(skills=[_folder("notes", _PINNED)]))
    registered_records(monkeypatch, {"agents": {"helper": FixtureRecord(owner=CALLER)}})
    with bound_caller(monkeypatch, admin=True), pytest.raises(ConflictError) as refused:
        await _delete(_PINNED)
    assert str(refused.value) == (
        "file notes/a.md cannot be deleted — held by:\n"
        "- agent 'helper' names 'notes/a.md' at skill notes\n"
        "remove those references first"
    )


@pytest.mark.parametrize("path", [_NEIGHBOUR, _INCLUDED], ids=["beside-a-pinned-file", "included-by-a-pinned-file"])
async def test_a_file_no_agent_pins_is_deleted(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    _agents(monkeypatch, helper=_agent(skills=[_folder("notes", _PINNED)]))
    assert path not in (await _delete(path)).items


async def test_every_agent_and_folder_pinning_a_file_is_a_holder_in_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _agents(
        monkeypatch,
        writer=_agent(skills=[_folder("notes", _PINNED, _NEIGHBOUR)], kind_folders=[_folder("rules", _PINNED)]),
        helper=_agent(kind_folders=[_folder("docs", "docs/b.md")]),
        plain=_agent(),
    )
    assert await agent_holders_of(frozenset({_PINNED, "docs/b.md", _INCLUDED})) == {
        "docs/b.md": [_holder(holder_kinds.AGENT, "helper", "kind folder docs", "docs/b.md")],
        _PINNED: [
            _holder(holder_kinds.AGENT, "writer", "skill notes", _PINNED),
            _holder(holder_kinds.AGENT, "writer", "kind folder rules", _PINNED),
        ],
    }
    assert len(reads) == 1


@pytest.mark.parametrize("given", [{"item": "guide", "version": "1.0"}, {}], ids=["by-item", "by-source"])
async def test_an_installed_skill_s_own_files_are_held_by_no_agent(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, str]
) -> None:
    _agents(monkeypatch, helper=_agent(skills=[_folder("guide", _INSTALLED, **given)]))
    assert await agent_holders_of(frozenset({_INSTALLED})) == {}


async def test_with_no_store_no_agent_is_read_and_none_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _agents(monkeypatch, helper=_agent(skills=[_folder("notes", _PINNED)]))
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: False)
    assert await agent_holders_of(frozenset({_PINNED})) == {}
    assert reads == []


async def test_an_agent_that_cannot_be_read_refuses_the_delete_as_an_unreadable_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _agents(monkeypatch)
    monkeypatch.setattr(AgentTemplateStore, "list_active", _boom)
    manager, store = _manager(dict(_STORED), held_alone=agent_holders_of)
    with pytest.raises(HolderUnreadableError, match=r"^file notes/a\.md cannot be deleted: a holder could not be read"):
        await manager.delete_object(_PINNED, standing=nullcontext())
    assert store.items == _STORED


async def test_an_agent_whose_folder_has_no_pinned_files_refuses_the_delete_as_an_unreadable_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _agents(monkeypatch, helper=_agent(skills=[StoredFolder(name="notes", source="notes")]))
    manager, _store = _manager(dict(_STORED), held_alone=agent_holders_of)
    with pytest.raises(HolderUnreadableError) as caught:
        await manager.delete_object(_PINNED, standing=nullcontext())
    assert str(caught.value.__cause__) == "agent helper version 3: skill notes has no pinned files"


async def test_a_set_with_a_file_an_agent_pins_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _agents(monkeypatch, helper=_agent(skills=[_folder("notes", _PINNED)]))
    manager, store = _manager(dict(_STORED), held_alone=agent_holders_of)
    with pytest.raises(StoredObjectHeldError) as caught:
        await manager.delete_template_dir("notes", [_NEIGHBOUR, _PINNED], standing=nullcontext())
    assert caught.value.holders == [_holder(holder_kinds.AGENT, "helper", "skill notes", _PINNED)]
    assert store.items == _STORED
