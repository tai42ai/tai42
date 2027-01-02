"""Whom the save of a binding is asked of: the use of each state it names of the saver, its programs' view of the
owner its runs act as.

Driven against the in-memory ``FakeStatesStore`` with access control on: ``bob`` saves. A restore is no principal's
use of a state, and its programs compose in the archived owner's view.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.conversations import TargetConversationConfig
from tai42_contract.hooks.models import HookParams
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetBody
from tai42_contract.states import AttachBody, StateAttach, StateBinding, StateNotFoundError
from tai42_contract.states.ownership import StateOwnership, StateTemplateOwnership
from tai42_contract.template import TemplatedText
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.utils.data.jq_errors import JqCompileError
from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

from tai42_skeleton.app import instance
from tai42_skeleton.backup import schedules_section
from tai42_skeleton.conversations.target_config import (
    ConversationTargetConfigStore,
    restore_target_config,
    write_target_config,
)
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.presets import definition
from tai42_skeleton.schedules.definition import check_schedule_definition
from tai42_skeleton.states.service.service import StatesService
from tai42_skeleton.tools.binding_save import (
    binding_save,
    restored_binding,
    saved_binding,
    validate_binding,
)
from tai42_skeleton.tools.programs_attach_guard import hook_holder

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.jq_owner_views import serve_owner_views
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import every_role_reads_every_feature
from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS
from ..states.fake_service_store import fake_store_of
from ._binding_save_fixtures import (
    STATE,
    TEMPLATE,
    InlineStorage,
    Stored,
    binding,
    door_app,
    guarded_service,
    owned_by,
    template,
)

_HOOK = hook_holder("status-hook")


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch, empty_jq_library: None) -> Iterator[StatesService]:
    """The service while ``bob`` acts, every principal live and its role reading every feature."""
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    Stored(monkeypatch, [])
    with guarded_service(monkeypatch) as service, bound_caller_identity("bob"):
        monkeypatch.setattr(instance, "_app", door_app(service))
        yield service


def _scoped(program: str) -> StateBinding:
    return StateBinding(states=[StateAttach(state=STATE.name, scope_expr=TemplatedText(content=program))])


async def _declared(svc: StatesService, owner: str = "bob", *, enabled: bool = True) -> None:
    await svc.put_declaration(STATE)
    fake_store_of(svc).own_state(STATE.name, StateOwnership(owner=owner, enabled=enabled))


# -- the use of a state ---------------------------------------------------------------------------


async def _saves(svc: StatesService) -> None:
    async with saved_binding(door_app(svc), _scoped("true"), holder=_HOOK, owner="alice"):
        pass


async def _judges(svc: StatesService) -> None:
    await validate_binding(door_app(svc), _scoped("true"), holder=_HOOK, owner="alice")


@pytest.mark.parametrize("save", [_saves, _judges])
async def test_a_save_is_the_saver_s_use_of_the_state_it_names(
    svc: StatesService, save: Callable[[StatesService], Awaitable[None]]
) -> None:
    refusal = rf"^state {STATE.name} is not yours or does not exist$"
    with pytest.raises(RecordOutOfReachError, match=refusal):
        await save(svc)

    await _declared(svc, "alice")
    with pytest.raises(RecordOutOfReachError, match=refusal):
        await save(svc)

    fake_store_of(svc).own_state(STATE.name, StateOwnership(owner="bob", enabled=False))
    with pytest.raises(RecordDisabledError):
        await save(svc)

    fake_store_of(svc).own_state(STATE.name, StateOwnership(owner="bob"))
    await save(svc)


async def test_a_restore_asks_nobody_the_use_of_the_state_it_names(svc: StatesService) -> None:
    await _declared(svc, "alice", enabled=False)

    async with restored_binding(door_app(svc), _scoped("true"), holder=_HOOK, owner="carol"):
        pass


# -- the use of a template its state holds -----------------------------------------------------------


async def _attached(svc: StatesService) -> None:
    """``alice``'s template attached on ``bob``'s state, shared with him; no more once this returns."""
    await _declared(svc)
    await svc.put_template(template("free"), replace=False)
    fake_store_of(svc).own_template(
        TEMPLATE, StateTemplateOwnership(owner="alice", visibility="shared", shared_with=["bob"])
    )
    await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    fake_store_of(svc).own_template(TEMPLATE, StateTemplateOwnership(owner="alice"))


_ATTACHES = binding(templates=[TEMPLATE])
_CALLS = binding(custom="named")


@pytest.mark.parametrize("used", [_ATTACHES, _CALLS])
async def test_a_save_that_uses_a_template_the_state_s_owner_can_no_longer_use_is_refused(
    svc: StatesService, used: StateBinding
) -> None:
    await _attached(svc)
    with pytest.raises(RecordOutOfReachError, match=rf"^state template {TEMPLATE} is not yours or does not exist$"):
        await validate_binding(door_app(svc), used, holder=_HOOK)

    fake_store_of(svc).own_template(TEMPLATE, StateTemplateOwnership(owner="bob", enabled=False))
    with pytest.raises(RecordDisabledError):
        await validate_binding(door_app(svc), used, holder=_HOOK)


async def test_the_template_is_asked_of_the_state_s_owner_whoever_saves(svc: StatesService) -> None:
    await _attached(svc)
    fake_store_of(svc).own_state(STATE.name, StateOwnership(owner="alice", visibility="shared", shared_with=["bob"]))

    await validate_binding(door_app(svc), _CALLS, holder=_HOOK)


async def test_a_save_of_a_template_deleted_under_its_state_is_refused(svc: StatesService) -> None:
    await _attached(svc)
    del fake_store_of(svc).templates[TEMPLATE]

    with pytest.raises(StateNotFoundError, match=rf"^state template {TEMPLATE} does not exist \(deleted\)$"):
        await validate_binding(door_app(svc), _ATTACHES, holder=_HOOK)


async def test_a_save_that_uses_nothing_of_the_template_and_a_restore_ask_nothing_of_it(svc: StatesService) -> None:
    await _attached(svc)

    await validate_binding(door_app(svc), _scoped("true"), holder=_HOOK)
    async with restored_binding(door_app(svc), _ATTACHES, holder=_HOOK, owner="carol"):
        pass


# -- the view its programs compose in -------------------------------------------------------------


def _hook(state_binding: StateBinding) -> HookParams:
    return HookParams(
        name="h1",
        topic="events",
        target_kind="tool",
        target_name="notify",
        owner="alice",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        state_binding=state_binding,
    )


async def _hook_saved(_svc: StatesService, binding: StateBinding) -> None:
    await InMemoryHooksManager(HooksSettings()).register(_hook(binding))


async def _hook_restored(_svc: StatesService, binding: StateBinding) -> None:
    await InMemoryHooksManager(HooksSettings()).restore(_hook(binding))


def _configs() -> ConversationTargetConfigStore:
    """A config store that takes every config it is given."""
    store = create_autospec(ConversationTargetConfigStore, instance=True)
    store.upsert.return_value = True
    return store


def _config(binding: StateBinding) -> TargetConversationConfig:
    return TargetConversationConfig(target_kind="tool", target_name="lookup", state_binding=binding)


async def _config_saved(_svc: StatesService, binding: StateBinding) -> None:
    await write_target_config(_config(binding), store=_configs())


async def _config_restored(_svc: StatesService, binding: StateBinding) -> None:
    await restore_target_config(_config(binding), store=_configs())


async def _schedule_saved(svc: StatesService, binding: StateBinding) -> None:
    async with binding_save(door_app(svc)) as save:
        await check_schedule_definition(save, binding, None, name="nightly")


async def _fired_once(svc: StatesService, binding: StateBinding) -> None:
    async with binding_save(door_app(svc)) as save:
        await check_schedule_definition(save, binding, None, name=None)


async def _preset_saved(_svc: StatesService, binding: StateBinding) -> None:
    body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[], state_binding=binding)
    async with definition.preset_body_save(body, name="p"):
        pass


async def _preset_judged(_svc: StatesService, binding: StateBinding) -> None:
    body = PresetBody(base_tool="echo", description="d", fixed_kwargs={}, extensions=[], state_binding=binding)
    await definition.check_preset_body(body, name="p")


async def _preset_restored(_svc: StatesService, binding: StateBinding) -> None:
    record = DocumentRecord(
        id=1,
        kind="preset",
        name="p",
        active_version=1,
        created_at="2024-01-01T00:00:00+00:00",
        ownership=DEPLOYMENT_PRESET_FIELDS | {"owner": "alice"},
    )
    body = {"base_tool": "echo", "description": "d", "state_binding": binding.model_dump(mode="json")}
    async with definition._open_restore_check() as check:
        await check(record, body)


@pytest.mark.parametrize(
    ("save", "owner"),
    [
        pytest.param(_hook_saved, "alice", id="hook"),
        pytest.param(_hook_restored, "alice", id="hook-restored"),
        pytest.param(_config_saved, "deployment", id="target-config"),
        pytest.param(_config_restored, "deployment", id="target-config-restored"),
        pytest.param(_schedule_saved, "bob", id="schedule"),
        pytest.param(_fired_once, "bob", id="run-once"),
        pytest.param(_preset_saved, "alice", id="preset"),
        pytest.param(_preset_judged, "alice", id="preset-dry-run"),
        pytest.param(_preset_restored, "alice", id="preset-restored"),
    ],
)
async def test_a_binding_s_programs_compose_in_the_view_of_the_owner_its_runs_act_as(
    svc: StatesService,
    monkeypatch: pytest.MonkeyPatch,
    save: Callable[[StatesService, StateBinding], Awaitable[None]],
    owner: str,
) -> None:
    async def presets_owner() -> str:
        return "alice"

    async def passes(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(definition, "texts_owner", lambda _preset: presets_owner)
    monkeypatch.setattr(definition, "_check_document", passes)
    await _declared(svc)
    others = {"alice", "bob", "deployment"} - {owner}
    serve_owner_views(**{owner: "def whose: true;"}, **dict.fromkeys(others, "def other: true;"))

    await save(svc, _scoped("whose"))
    with pytest.raises(JqCompileError, match="other/0 is not defined"):
        await save(svc, _scoped("other"))


@pytest.mark.usefixtures("schedule_store")
async def test_a_restored_schedule_s_programs_compose_in_the_archived_owner_s_view(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _KeysPass:
        async def assert_usable(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    monkeypatch.setattr(schedules_section, "RunsAsScan", _KeysPass)
    await _declared(svc)
    serve_owner_views(alice="def whose: true;", bob="def other: true;")
    imported: list[Any] = []

    class _Tools:
        async def run_tool(self, key: str, arguments: dict[str, Any]) -> Any:
            imported.extend(row["name"] for row in arguments["schedules"])
            return {"created": 1, "updated": 0, "skipped": 0, "skipped_existing": [], "errors": []}

    def row(name: str, program: str, ownership: dict[str, Any]) -> dict[str, Any]:
        kwargs = {"tool": "cleanup", SCHEDULE_STATE_BINDING_ARG: _scoped(program).model_dump()}
        return {"name": name, "kwargs": kwargs, "ownership": ownership}

    rows = [
        row("hers", "whose", owned_by("alice")),
        row("others", "other", owned_by("alice")),
        row("nobodys", "whose", {**owned_by("alice"), "owner": None}),
    ]
    with tai42_app.bound(SimpleNamespace(storage=InlineStorage(), tools=_Tools())):
        report = await schedules_section._import_schedules(rows)

    assert imported == ["hers"]
    undefined, ownerless = report.errors
    assert undefined.startswith("schedule 'others' (row 1): ")
    assert "other/0 is not defined" in undefined
    assert ownerless.startswith("schedule 'nobodys' (row 2): owner")
