"""The platform attach validator that keeps stored door bindings' custom jq off a ``programs`` state.

Every write that makes a state hold a ``reads: "programs"`` template — an attach, a template
replace, a binding's own declared templates — is refused while a stored door binding holds a
custom injection or update jq on that state, accepted without one, and a ``free`` template
reads no stored binding. The stored binding of the holder being saved is not judged: the save
replaces it. Driven against the in-memory ``FakeStatesStore`` (no live database).
"""

from __future__ import annotations

from collections.abc import Collection
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord
from tai42_contract.conversations import TargetConversationConfig
from tai42_contract.states import StateBinding
from tai42_contract.states.errors import TemplateInUseError, TemplateValidationError
from tai42_contract.states.models import AttachBody
from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

from tai42_skeleton.access_control import feature_reach
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.tools import binding_save, programs_attach_guard
from tai42_skeleton.tools.programs_attach_guard import (
    conversation_config_holder,
    hook_holder,
    preset_holder,
    schedule_holder,
)

from ._binding_save_fixtures import STATE as _STATE
from ._binding_save_fixtures import TEMPLATE as _TEMPLATE
from ._binding_save_fixtures import Stored as _Stored
from ._binding_save_fixtures import binding as _binding
from ._binding_save_fixtures import door_app as _door_app
from ._binding_save_fixtures import guarded_service, readable_holders
from ._binding_save_fixtures import template as _template

pytestmark = pytest.mark.usefixtures("acting_deployment", "ownership_gate_off", "empty_jq_library")


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch):
    with guarded_service(monkeypatch) as service:
        yield service


async def _save(svc: StatesService, binding: StateBinding, holder: programs_attach_guard.BindingHolder) -> None:
    """Save ``binding`` for ``holder`` through a binding save region whose door write completes."""
    async with binding_save.saved_binding(_door_app(svc), binding, holder=holder):
        pass


@pytest.mark.parametrize("slot", ["injection", "update"])
async def test_an_attach_of_a_programs_template_is_refused_while_a_stored_binding_holds_a_custom_slot(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, slot: str
) -> None:
    _Stored(monkeypatch, [(preset_holder("echo-run"), _binding(custom=slot))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("programs"), replace=False)
    with pytest.raises(TemplateValidationError) as refused:
        await svc.attach(_STATE.name, _TEMPLATE, AttachBody(path=[_TEMPLATE]))
    assert str(refused.value) == (
        f"preset 'echo-run' state binding {slot} jq on state 'alerts' is refused: the state holds the programs "
        f"template(s) ['rows-view'], read and changed only through its template's programs; use a template_jq {slot}"
    )
    assert await svc.list_attachments(_STATE.name) == []


async def test_a_holder_the_caller_may_not_read_is_told_to_exist_and_not_named(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Stored(monkeypatch, [(hook_holder("status-hook"), _binding(custom="injection"))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("programs"), replace=False)

    async def refusal() -> str:
        with pytest.raises(TemplateValidationError) as refused:
            await svc.attach(_STATE.name, _TEMPLATE, AttachBody(path=[_TEMPLATE]))
        return str(refused.value)

    rule = (
        "injection jq on state 'alerts' is refused: the state holds the programs template(s) ['rows-view'], "
        "read and changed only through its template's programs; use a template_jq injection"
    )
    assert await refusal() == f"hook 'status-hook' state binding {rule}"
    readable_holders(monkeypatch, lambda name: name != "status-hook")
    assert await refusal() == f"a stored state binding you may not read: its {rule}"


async def test_a_holder_of_a_feature_the_callers_role_may_not_read_is_not_named(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none_readable(_tags: Collection[str]) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(feature_reach, "readable_feature_tags", none_readable)
    _Stored(monkeypatch, [(conversation_config_holder("tool", "lookup"), _binding(custom="update"))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("programs"), replace=False)
    with pytest.raises(TemplateValidationError, match=r"^a stored state binding you may not read: its update jq"):
        await svc.attach(_STATE.name, _TEMPLATE, AttachBody(path=[_TEMPLATE]))


async def test_a_template_replace_to_programs_is_refused_while_a_stored_binding_holds_a_custom_slot(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Stored(monkeypatch, [(hook_holder("status-hook"), _binding(custom="injection"))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("free"), replace=False)
    await svc.attach(_STATE.name, _TEMPLATE, AttachBody(path=[_TEMPLATE]))
    with pytest.raises(TemplateInUseError, match="hook 'status-hook' state binding injection jq on state 'alerts'"):
        await svc.put_template(_template("programs"), replace=True)
    stored = await svc.get_template(_TEMPLATE)
    assert stored is not None
    assert stored.reads == "free"


async def test_a_binding_declaring_a_programs_template_is_refused_while_another_stored_binding_holds_a_custom_slot(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Stored(monkeypatch, [(schedule_holder("nightly"), _binding(custom="update"))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("programs"), replace=False)
    with pytest.raises(TemplateValidationError, match="schedule 'nightly' state binding update jq on state 'alerts'"):
        await _save(svc, _binding(custom="none", templates=[_TEMPLATE]), preset_holder("echo-run"))
    assert await svc.list_attachments(_STATE.name) == []


async def test_each_write_is_accepted_when_no_stored_binding_holds_a_custom_slot_on_the_state(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = StateBinding.model_validate(
        {
            "states": [
                {
                    "state": "other",
                    "subject_expr": {"content": ".id"},
                    "input_injections": [{"jq": {"content": "."}, "into": "x"}],
                }
            ]
        }
    )
    stored = _Stored(monkeypatch, [(preset_holder("named"), _binding()), (hook_holder("elsewhere"), other)])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("free"), replace=False)
    await svc.attach(_STATE.name, _TEMPLATE, AttachBody(path=[_TEMPLATE]))
    await svc.put_template(_template("programs"), replace=True)
    await svc.detach(_STATE.name, _TEMPLATE)
    await _save(svc, _binding(custom="none", templates=[_TEMPLATE]), preset_holder("echo-run"))
    assert [row["template"] for row in await svc.list_attachments(_STATE.name)] == [_TEMPLATE]
    # The guard judged each write on the programs template: the replace, the save's validation, its attach.
    assert stored.reads == 3


async def test_a_holder_re_saving_its_own_binding_is_judged_by_its_new_version_not_its_stored_one(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stored preset's custom injection is replaced, in the same save, by a template_jq
    # injection and the programs template it reads.
    _Stored(monkeypatch, [(preset_holder("echo-run"), _binding(custom="injection"))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("programs"), replace=False)
    await _save(svc, _binding(custom="named", templates=[_TEMPLATE]), preset_holder("echo-run"))
    assert [row["template"] for row in await svc.list_attachments(_STATE.name)] == [_TEMPLATE]


async def test_a_holder_re_saving_its_binding_is_refused_by_another_holders_stored_custom_slot(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same name in another holder family is another holder.
    _Stored(
        monkeypatch,
        [
            (preset_holder("echo-run"), _binding(custom="injection")),
            (hook_holder("echo-run"), _binding(custom="update")),
        ],
    )
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("programs"), replace=False)
    with pytest.raises(TemplateValidationError, match="hook 'echo-run' state binding update jq on state 'alerts'"):
        await _save(svc, _binding(custom="named", templates=[_TEMPLATE]), preset_holder("echo-run"))
    assert await svc.list_attachments(_STATE.name) == []


async def test_a_free_template_reads_no_stored_binding(svc: StatesService, monkeypatch: pytest.MonkeyPatch) -> None:
    stored = _Stored(monkeypatch, [(preset_holder("echo-run"), _binding(custom="injection"))])
    await svc.put_declaration(_STATE)
    await svc.put_template(_template("free"), replace=False)
    await svc.attach(_STATE.name, _TEMPLATE, AttachBody(path=[_TEMPLATE]))
    await svc.put_template(_template("free"), replace=True)
    await svc.update_attachment_declarations(_STATE.name, _TEMPLATE, {})
    assert stored.reads == 0


async def test_the_stored_door_bindings_are_read_from_every_holder_family(monkeypatch: pytest.MonkeyPatch) -> None:
    import tai42_skeleton.conversations.cache as cache_mod
    import tai42_skeleton.hooks.cache as hooks_cache
    import tai42_skeleton.operations.schedules as schedules_mod
    from tai42_skeleton.app import instance
    from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
    from tai42_skeleton.conversations.settings import ConversationsSettings
    from tai42_skeleton.presets.store import stored_preset_body

    binding = _binding(custom="injection")
    raw = binding.model_dump(mode="json", exclude_none=True)

    async def list_active_bodies() -> dict[str, Any]:
        return {
            "echo-run": stored_preset_body({"base_tool": "echo", "description": "d", "state_binding": raw}),
            "plain": stored_preset_body({"base_tool": "echo", "description": "d"}),
        }

    monkeypatch.setattr(
        instance, "app", SimpleNamespace(presets=SimpleNamespace(list_active_bodies=list_active_bodies)), raising=False
    )

    class _ConfigStore:
        async def list(self) -> tuple[dict[tuple[str, str], TargetConversationConfig], int]:
            config = TargetConversationConfig(target_kind="tool", target_name="lookup", state_binding=binding)
            return {("tool", "lookup"): config}, 0

    manager = RedisConversationsManager(ConversationsSettings())
    manager.target_configs = _ConfigStore()  # type: ignore[assignment]  # the accessor serves the double
    monkeypatch.setattr(cache_mod, "get_conversations_manager", lambda: manager)

    async def list_hooks() -> dict[str, Any]:
        return {"h1": SimpleNamespace(name="status-hook", state_binding=binding)}

    monkeypatch.setattr(hooks_cache, "get_hooks_manager", lambda: SimpleNamespace(list_hooks=list_hooks))

    async def export() -> list[ScheduleRecord]:
        def record(name: str, kwargs: dict[str, Any]) -> ScheduleRecord:
            return ScheduleRecord(
                name=name,
                target_kind="tool",
                target_name="send",
                kwargs=kwargs,
                cadence=IntervalCadence(every=60),
                paused=False,
                ownership=ScheduleOwnership(owner="k-fire", visibility="private", enabled=True, shared_with=None),
            )

        return [record("nightly", {SCHEDULE_STATE_BINDING_ARG: raw}), record("unbound", {})]

    monkeypatch.setattr(schedules_mod, "export_schedules_raw", export)

    assert await programs_attach_guard._stored_door_bindings() == [
        (preset_holder("echo-run"), binding),
        (conversation_config_holder("tool", "lookup"), binding),
        (hook_holder("status-hook"), binding),
        (schedule_holder("nightly"), binding),
    ]


def test_the_platform_validator_registers_on_the_states_facet(monkeypatch: pytest.MonkeyPatch) -> None:
    from tai42_skeleton.app import instance

    registered: list[object] = []
    states = SimpleNamespace(register_attach_validator=registered.append)
    monkeypatch.setattr(instance, "app", SimpleNamespace(states=states), raising=False)
    programs_attach_guard.register_platform_attach_validators()
    assert registered == [programs_attach_guard.refuse_custom_slots_on_programs_attach]
