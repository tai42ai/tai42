"""Who holds a state and who holds a state template: the platform's listers, and what registers them.

Each lister reads its holder kind's store once and answers, by state name, the records whose binding
names the state and those that run a state tool with the state's name fixed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord
from tai42_contract.conversations.targets import TargetConversationConfig
from tai42_contract.hooks import HookParams, HookSubject
from tai42_contract.presets import PresetBody
from tai42_contract.states import StateAttach, StateBinding
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, STATE_KIND, STATE_TEMPLATE_KIND
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG, SCHEDULE_SUBJECT_ARG

import tai42_skeleton.conversations.cache as conversations_cache
import tai42_skeleton.hooks.cache as hooks_cache
import tai42_skeleton.operations.schedules as schedules_ops
import tai42_skeleton.states.db as states_db
from tai42_skeleton.app.facets.tools import ToolsFacet
from tai42_skeleton.jq_library.callers import library_file_callers, template_file_callers
from tai42_skeleton.operations import NotSupportedError
from tai42_skeleton.states import consumers
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.states.store import PostgresStatesStore
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.delete_referees import ToolDeleteRefereeRegistry

from .fake_service_store import _STATE

_ASKED = frozenset({"alerts", "status"})


def _binding(*states: str) -> StateBinding:
    subject = TemplatedText(content='{kind: "thread", key: "k"}')
    return StateBinding(states=[StateAttach(state=state, subject_expr=subject) for state in states])


def _summaries(held: dict[str, list[ReferenceHolder]]) -> dict[str, list[str]]:
    return {state: [holder.summary for holder in holders] for state, holders in held.items()}


def _app(monkeypatch: pytest.MonkeyPatch, bodies: dict[str, PresetBody], **facets: Any) -> SimpleNamespace:
    """The live app over ``bodies``, the active and registered presets, and any other facet."""

    async def list_active_bodies() -> dict[str, PresetBody]:
        return bodies

    app = SimpleNamespace(
        presets=SimpleNamespace(list_active_bodies=list_active_bodies),
        preset_manager=SimpleNamespace(is_registered=bodies.__contains__, get_spec=bodies.__getitem__),
        **facets,
    )
    monkeypatch.setattr(consumers.instance, "_app", app)
    return app


def _preset(base_tool: str, **fields: Any) -> PresetBody:
    return PresetBody(base_tool=base_tool, description="d", **fields)


# -- presets -----------------------------------------------------------------------------------


async def test_a_preset_holds_each_state_its_binding_names_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _app(
        monkeypatch,
        {
            "p": _preset("echo", state_binding=_binding("alerts", "alerts", "status", "other")),
            "free": _preset("echo"),
        },
    )
    assert await consumers.preset_holders(_ASKED) == {
        "alerts": [holder_kinds.PRESET.holder(name="p", summary="preset 'p' binds state 'alerts'")],
        "status": [holder_kinds.PRESET.holder(name="p", summary="preset 'p' binds state 'status'")],
    }


@pytest.mark.parametrize("tool", ["state_read", "state_replace", "state_merge", "state_apply", "state_apply_program"])
async def test_a_preset_over_a_state_tool_holds_the_state_it_fixes(monkeypatch: pytest.MonkeyPatch, tool: str) -> None:
    _app(monkeypatch, {"p": _preset(tool, fixed_kwargs={"state": "alerts"}), "open": _preset(tool)})
    assert _summaries(await consumers.preset_holders(_ASKED)) == {
        "alerts": [f"preset 'p' runs {tool!r} with state 'alerts'"]
    }


async def test_a_state_argument_names_a_state_only_where_the_tool_is_a_state_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routed = _preset(
        "state_read",
        input_schema={"type": "object", "properties": {"state": {"type": "string"}}},
        input_map="{state: .state}",
    )
    bodies = {
        "reader": _preset("state_read"),
        "over": _preset("reader", fixed_kwargs={"state": "alerts"}),
        "other-tool": _preset("echo", fixed_kwargs={"state": "alerts"}),
        "routed": routed,
        "over-routed": _preset("routed", fixed_kwargs={"state": "alerts"}),
        "not-a-name": _preset("state_read", fixed_kwargs={"state": ["alerts"]}),
        "saved-call": _preset("model_call", fixed_kwargs={"tools": ["state_read"]}),
    }
    _app(monkeypatch, bodies)
    assert _summaries(await consumers.preset_holders(_ASKED)) == {
        "alerts": ["preset 'over' runs 'state_read' with state 'alerts'"]
    }


# -- conversation target configs ---------------------------------------------------------------


def _configs(
    monkeypatch: pytest.MonkeyPatch, configs: list[TargetConversationConfig], *, durable: bool = True, unreadable=0
) -> None:
    async def read() -> tuple[dict[tuple[str, str], TargetConversationConfig], int]:
        assert durable
        return {(config.target_kind, config.target_name): config for config in configs}, unreadable

    manager = SimpleNamespace(durable=durable, target_configs=SimpleNamespace(list=read))
    monkeypatch.setattr(conversations_cache, "get_conversations_manager", lambda: manager)


async def test_a_conversation_config_holds_the_state_its_binding_names(monkeypatch: pytest.MonkeyPatch) -> None:
    bound = TargetConversationConfig(target_kind="tool", target_name="echo", state_binding=_binding("alerts"))
    _configs(monkeypatch, [bound, TargetConversationConfig(target_kind="tool", target_name="free")])
    assert await consumers.conversation_config_holders(_ASKED) == {
        "alerts": [
            holder_kinds.CONVERSATION_CONFIG.holder(
                name="echo",
                locator={"target_kind": "tool"},
                summary="conversation config tool/echo binds state 'alerts'",
            )
        ]
    }


async def test_an_unreadable_config_fails_the_read_and_no_durable_store_holds_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configs(monkeypatch, [], unreadable=1)
    with pytest.raises(RuntimeError, match="1 stored conversation config"):
        await consumers.conversation_config_holders(_ASKED)
    _configs(monkeypatch, [], durable=False)
    assert await consumers.conversation_config_holders(_ASKED) == {}


# -- hooks -------------------------------------------------------------------------------------


def _hook(name: str, **fields: Any) -> HookParams:
    return HookParams.model_validate(
        {
            "owner": "k-1",
            "name": name,
            "topic": "alerts",
            "target_kind": "tool",
            "target_name": "notify",
            "runs_as": "k-1",
            "runs_as_fingerprint": "fp-1",
            **fields,
        }
    )


async def test_a_hook_holds_the_state_it_binds_or_runs_a_state_tool_on(monkeypatch: pytest.MonkeyPatch) -> None:
    of_the_subject_kind = HookSubject(
        target_kind="agent", target_name="a", kind="thread", key_expr=TemplatedText(content=".id")
    )
    hooks = [
        _hook("writer", target_name="state_merge", tool_kwargs={"state": "alerts"}),
        _hook("binder", state_binding=_binding("alerts")),
        _hook("of-the-subject-kind", subject=of_the_subject_kind),
    ]

    async def list_hooks() -> dict[str, HookParams]:
        return {hook.name: hook for hook in hooks}

    _app(monkeypatch, {})
    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=list_hooks))
    assert await consumers.hook_holders(_ASKED) == {
        "alerts": [
            holder_kinds.HOOK.holder(name="binder", summary="hook 'binder' binds state 'alerts'"),
            holder_kinds.HOOK.holder(name="writer", summary="hook 'writer' runs 'state_merge' with state 'alerts'"),
        ]
    }


# -- schedules ---------------------------------------------------------------------------------


def _schedule(name: str, target_name: str, kwargs: dict[str, Any], *, paused: bool = False) -> ScheduleRecord:
    return ScheduleRecord(
        name=name,
        target_kind="tool",
        target_name=target_name,
        kwargs=kwargs,
        cadence=IntervalCadence(every=60),
        paused=paused,
        ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
    )


def _schedules(monkeypatch: pytest.MonkeyPatch, read: Callable[[], Awaitable[list[ScheduleRecord]]]) -> None:
    _app(monkeypatch, {})
    monkeypatch.setattr(schedules_ops, "export_schedules_raw", read)


async def test_a_schedule_holds_the_state_it_binds_or_runs_a_state_tool_on(monkeypatch: pytest.MonkeyPatch) -> None:
    subject = {"target_kind": "agent", "target_name": "a", "kind": "thread", "key": "t-1"}

    async def read() -> list[ScheduleRecord]:
        return [
            _schedule("binder", "send", {SCHEDULE_STATE_BINDING_ARG: _binding("status").model_dump(mode="json")}),
            _schedule("reader", "state_read", {"state": "alerts"}, paused=True),
            _schedule("of-the-subject-kind", "send", {SCHEDULE_SUBJECT_ARG: subject}),
        ]

    _schedules(monkeypatch, read)
    assert await consumers.schedule_holders(_ASKED) == {
        "status": [holder_kinds.SCHEDULE.holder(name="binder", summary="schedule 'binder' binds state 'status'")],
        "alerts": [
            holder_kinds.SCHEDULE.holder(
                name="reader", summary="schedule 'reader' runs 'state_read' with state 'alerts'"
            )
        ],
    }


async def test_no_scheduling_backend_holds_no_state(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read() -> list[ScheduleRecord]:
        raise NotSupportedError("no installed backend exposes scheduling tools")

    _schedules(monkeypatch, read)
    assert await consumers.schedule_holders(_ASKED) == {}


# -- a template's attachments ------------------------------------------------------------------


async def test_a_template_is_held_by_each_state_it_is_attached_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def attaching(_store: PostgresStatesStore, templates: list[str]) -> list[tuple[str, str]]:
        assert templates == ["board", "notes"]
        return [("board", "alerts"), ("board", "status")]

    monkeypatch.setattr(PostgresStatesStore, "list_states_attaching", attaching)
    asked = frozenset({"notes", "board"})
    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    assert await consumers.template_attachment_holders(asked) == {
        "board": [
            holder_kinds.STATE_DECLARATION.holder(name="alerts", summary="state declaration 'alerts' attaches 'board'"),
            holder_kinds.STATE_DECLARATION.holder(name="status", summary="state declaration 'status' attaches 'board'"),
        ]
    }
    monkeypatch.setattr(states_db, "states_store_configured", lambda: False)
    assert await consumers.template_attachment_holders(asked) == {}


# -- the registrations -------------------------------------------------------------------------


async def test_a_state_s_read_and_the_state_kind_s_referee_answer_the_same_holders(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    registry = ToolDeleteRefereeRegistry()
    tools = ToolsFacet(SimpleNamespace(_delete_referee_registry=registry))  # type: ignore[arg-type]
    bodies = {"p": _preset("echo", state_binding=_binding("alerts"))}
    _app(monkeypatch, bodies, states=unbound_svc, _states_service=unbound_svc, tools=tools)
    _configs(monkeypatch, [])

    async def none_stored() -> Any:
        return {}

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=none_stored))
    monkeypatch.setattr(schedules_ops, "export_schedules_raw", none_stored)
    await unbound_svc.put_declaration(_STATE)
    consumers.register_platform_consumer_listers()

    held = [holder_kinds.PRESET.holder(name="p", summary="preset 'p' binds state 'alerts'")]
    [referee] = tools.delete_referees(STATE_KIND.key)
    assert await unbound_svc.consumers("alerts") == held
    assert await referee(frozenset({"alerts", "status"})) == {"alerts": held, "status": []}
    assert (await unbound_svc.stats("alerts"))["consumers"] == 1
    assert tools.delete_referees(STATE_TEMPLATE_KIND.key) == [
        consumers.template_attachment_holders,
        template_file_callers,
    ]
    assert tools.delete_referees(JQ_LIBRARY_FILE_KIND.key) == [library_file_callers]
    assert tools.delete_referees() == []


async def test_a_lister_that_answers_a_state_it_was_not_asked_fails_the_read(unbound_svc: StatesService) -> None:
    async def lister(_states: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        return {"other": []}

    await unbound_svc.put_declaration(_STATE)
    unbound_svc.register_consumer_lister("relay", lister)
    with pytest.raises(TypeError, match=r"for \['alerts'\]; a referee answers a dict from asked names"):
        await unbound_svc.consumers("alerts")
