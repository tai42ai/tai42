"""The binding save region: one fleet-wide lock, one validation, attachments kept only if the save completes.

Driven against the in-memory ``FakeStatesStore`` (no live database) through the states service
and its facet, with the platform attach validator registered. A door's region admits its
binding — validated, its absent declared templates attached — then the door writes its definition
inside it; a body that raises detaches what the region attached. A restore's region attaches
nothing. Tests named as design pins (the success path keeping its attachments, ``check_attach``)
pin the design rather than a failure the region fixes.
"""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.hooks.models import HookParams
from tai42_contract.ownership import RecordOutOfReachError
from tai42_contract.states import StateBinding
from tai42_contract.states.errors import (
    AttachConflictError,
    DeclarationInUseError,
    SchemaNarrowsError,
    StatePendingSaveTimeoutError,
    StatesError,
    TemplateInUseError,
    TemplateValidationError,
    ValueValidationError,
)
from tai42_contract.states.models import AttachBody, WriteOrigin
from tai42_contract.tools import ReferenceHolder
from tai42_contract.versioning.models import DocumentRecord
from tai42_kit.time_testing import WAIT_TIMEOUT_S
from tai42_kit.utils.data.jq_library import bound_view

from tai42_skeleton.app import instance
from tai42_skeleton.backup import schedules_section
from tai42_skeleton.conversations.target_config import write_target_config
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.states.service import StatesService
from tai42_skeleton.tools import holder_kinds
from tai42_skeleton.tools.binding_save import (
    BindingSaveUndoError,
    binding_save,
    is_binding_refusal,
    saved_binding,
    validate_binding,
)
from tai42_skeleton.tools.programs_attach_guard import (
    conversation_config_holder,
    hook_holder,
    preset_holder,
)
from tai42_skeleton.versioning.restore_checks import restore_check_opener

from .._fakes.access_control_gate import set_access_control
from .._fakes.preset_ownership import DEPLOYMENT_PRESET_FIELDS
from ..states.fake_service_store import _subject
from ._binding_save_fixtures import (
    STATE,
    TEMPLATE,
    InlineStorage,
    Stored,
    binding,
    door_app,
    fake_store,
    guarded_service,
    owned_by,
)
from ._binding_save_fixtures import template as make_template

pytestmark = pytest.mark.usefixtures("acting_deployment", "ownership_gate_off", "empty_jq_library")

_OTHER = "other-view"
_RECORD = {"title": "one"}


@pytest.fixture
def svc(monkeypatch: pytest.MonkeyPatch):
    with guarded_service(monkeypatch) as service:
        monkeypatch.setattr(instance, "build_app", lambda: door_app(service))
        yield service


async def _declared(svc: StatesService, *templates: tuple[str, str]) -> None:
    """Declare the state and store each ``(name, reads)`` template, none attached."""
    await svc.put_declaration(STATE)
    for name, reads in templates:
        await svc.put_template(make_template(reads, name=name), replace=False)


async def _attached(svc: StatesService) -> list[str]:
    return [row["template"] for row in await svc.list_attachments(STATE.name)]


async def _record(svc: StatesService) -> dict[str, Any]:
    record = await svc.read(STATE.name, _subject())
    assert record is not None
    return record.data


class _WriteFailedError(RuntimeError):
    """The door's definition write failed after the region admitted its binding."""


async def _door_save(
    svc: StatesService,
    saving: StateBinding,
    *,
    during: Callable[[], Awaitable[None]] | None = None,
    write_fails: BaseException | None = None,
) -> None:
    """A door's save of ``saving`` for preset ``p``: admit, run ``during``, then write or fail."""
    async with saved_binding(door_app(svc), saving, holder=preset_holder("p")):
        if during is not None:
            await during()
        fake_store(svc).events.append(("write",))
        if write_fails is not None:
            raise write_fails


def _write_failed() -> _WriteFailedError:
    return _WriteFailedError("the definition write failed")


# -- one save -------------------------------------------------------------------------------------


async def test_a_binding_refused_by_the_programs_rule_attaches_nothing(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The holder's own stored binding is not judged (the save replaces it); its new version, with a
    # custom injection on the state, declares the programs template: refused before any attach.
    Stored(monkeypatch, [(preset_holder("echo-run"), binding(custom="injection"))])
    await _declared(svc, (TEMPLATE, "programs"))
    with pytest.raises(ValueValidationError):
        async with saved_binding(
            door_app(svc), binding(custom="injection", templates=[TEMPLATE]), holder=preset_holder("echo-run")
        ):
            pass
    assert await _attached(svc) == []


async def test_a_failed_door_write_detaches_what_the_save_attached(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "programs"))
    seen: list[list[str]] = []

    async def _look() -> None:
        seen.append(await _attached(svc))

    with pytest.raises(_WriteFailedError):
        await _door_save(svc, binding(templates=[TEMPLATE]), during=_look, write_fails=_write_failed())
    assert seen == [[TEMPLATE]]
    assert await _attached(svc) == []


async def test_a_completed_door_write_keeps_what_the_save_attached(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Design pin: a body that completes keeps every admission's attachments.
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "programs"))
    await _door_save(svc, binding(templates=[TEMPLATE]))
    assert await _attached(svc) == [TEMPLATE]


async def test_only_the_attachments_this_save_made_are_detached(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"), (_OTHER, "free"))
    await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    seen: list[list[str]] = []

    async def _look() -> None:
        seen.append(sorted(await _attached(svc)))

    with pytest.raises(_WriteFailedError):
        await _door_save(svc, binding(templates=[TEMPLATE, _OTHER]), during=_look, write_fails=_write_failed())
    assert seen == [sorted([TEMPLATE, _OTHER])]
    assert await _attached(svc) == [TEMPLATE]


@pytest.mark.parametrize("step", ["check_attach", "attach"])
@pytest.mark.parametrize(
    ("refusal", "message"),
    [
        (SchemaNarrowsError, "stored records that do not fit template 'rows-view'"),
        (DeclarationInUseError, "pending saves that stand against attaching template 'rows-view'"),
    ],
)
async def test_an_attach_the_stored_data_refuses_is_told_by_the_two_names_and_logged_in_full(
    svc: StatesService,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    refusal: type[StatesError],
    message: str,
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    full = refusal("subject thread/t1: 'one' does not fit", extra={"reasons": ["one"], "held": [{"key": "t1"}]})

    async def _refuse(*args: Any, **kwargs: Any) -> None:
        raise full

    monkeypatch.setattr(svc, step, _refuse)
    with pytest.raises(refusal, match=f"^state 'alerts' has {message}") as caught:
        await _door_save(svc, binding(templates=[TEMPLATE]))
    assert "t1" not in str(caught.value)
    assert caught.value.extra == {"state": "alerts", "template": "rows-view"}
    assert caught.value.__cause__ is None
    assert "t1" not in "".join(traceback.format_exception(caught.value))
    assert "subject thread/t1: 'one' does not fit" in caplog.text


async def test_an_attach_that_waits_out_a_pending_save_names_no_subject_and_logs_it(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    full = StatePendingSaveTimeoutError("subject thread/t1 still has pending save 7 after 30.0s", save_id="7")

    async def _time_out(*args: Any, **kwargs: Any) -> None:
        raise full

    monkeypatch.setattr(svc, "attach", _time_out)
    with pytest.raises(StatePendingSaveTimeoutError, match=r"^state 'alerts' still has a pending save") as caught:
        await _door_save(svc, binding(templates=[TEMPLATE]))
    assert "t1" not in str(caught.value)
    assert caught.value.save_id == "7"
    assert caught.value.__cause__ is None
    assert "t1" not in "".join(traceback.format_exception(caught.value))
    assert "subject thread/t1 still has pending save 7" in caplog.text


async def test_a_detach_that_fails_raises_the_undo_error_from_the_write_failure(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))

    async def _refuse_delete(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("database down")

    async def _break_detach() -> None:
        monkeypatch.setattr(fake_store(svc), "delete_attachment", _refuse_delete)

    write_failed = _write_failed()
    with pytest.raises(BindingSaveUndoError) as caught:
        await _door_save(svc, binding(templates=[TEMPLATE]), during=_break_detach, write_fails=write_failed)
    assert caught.value.__cause__ is write_failed
    assert str(caught.value) == (
        "the binding save did not complete and its attachments could not all be detached: template 'rows-view' "
        "on state 'alerts' attached for preset 'p'; the server log tells why"
    )
    assert "database down" in caplog.text
    assert is_binding_refusal(caught.value) is False


@pytest.mark.usefixtures("door_context")
@pytest.mark.parametrize("value", [{"rows": [{"id": 1}]}, {}], ids=["filled", "empty"])
async def test_an_undo_keeps_the_attachment_a_record_gained_a_value_under_and_logs_the_record(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: dict[str, Any]
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"), (_OTHER, "free"))
    document = {**_RECORD, TEMPLATE: value}

    async def _gain() -> None:
        await svc.replace(STATE.name, _subject(), document, origin=WriteOrigin())

    write_failed = _write_failed()
    with pytest.raises(BindingSaveUndoError, match="template 'rows-view' on state 'alerts'") as caught:
        await _door_save(svc, binding(templates=[TEMPLATE, _OTHER]), during=_gain, write_fails=write_failed)
    assert caught.value.__cause__ is write_failed
    assert "holds a value" not in str(caught.value)
    assert "t1 holds a value at ['rows-view']" in caplog.text
    assert await _attached(svc) == [TEMPLATE]
    assert await _record(svc) == document


async def test_the_dry_run_consults_the_attach_validators_and_attaches_nothing(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [(hook_holder("status-hook"), binding(custom="update"))])
    await _declared(svc, (TEMPLATE, "programs"))
    with pytest.raises(TemplateValidationError, match="hook 'status-hook' state binding update jq on state 'alerts'"):
        await validate_binding(door_app(svc), binding(templates=[TEMPLATE]), holder=preset_holder("x"))
    assert await _attached(svc) == []


async def test_the_dry_run_does_not_judge_the_holders_own_stored_binding(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [(preset_holder("echo-run"), binding(custom="injection"))])
    await _declared(svc, (TEMPLATE, "programs"))
    await validate_binding(door_app(svc), binding(templates=[TEMPLATE]), holder=preset_holder("echo-run"))
    assert await _attached(svc) == []


# -- the lock -------------------------------------------------------------------------------------


@pytest.mark.parametrize("fails", [False, True])
async def test_the_lock_is_held_from_before_the_attach_until_after_the_door_write(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    events = fake_store(svc).events
    events.clear()
    if fails:
        with pytest.raises(_WriteFailedError):
            await _door_save(svc, binding(templates=[TEMPLATE]), write_fails=_write_failed())
    else:
        await _door_save(svc, binding(templates=[TEMPLATE]))
    expected = [("enter",), ("attach", STATE.name, TEMPLATE), ("write",)]
    if fails:
        expected.append(("detach", STATE.name, TEMPLATE))
    assert events == [*expected, ("exit",)]


async def test_an_attach_inside_the_region_re_enters_the_lock_and_another_task_waits_for_it(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The lock is one database lock per holding task: a write the region's own task makes re-enters
    # it (taking it twice from one session would wait forever), any other task waits for the region.
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"), (_OTHER, "free"))
    events = fake_store(svc).events
    events.clear()
    outside: asyncio.Task[None] | None = None

    async def _attach_other() -> None:
        await svc.attach(STATE.name, _OTHER, AttachBody(path=[_OTHER]))

    async with binding_save(door_app(svc)):
        await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
        outside = asyncio.get_running_loop().create_task(_attach_other(), context=_fresh_context())
        await asyncio.sleep(0.01)
        assert not outside.done()
        assert events.count(("enter",)) == 1
    await asyncio.wait_for(outside, WAIT_TIMEOUT_S)
    assert events == [
        ("enter",),
        ("attach", STATE.name, TEMPLATE),
        ("exit",),
        ("enter",),
        ("attach", STATE.name, _OTHER),
        ("exit",),
    ]


async def test_a_template_replace_waits_for_a_binding_save_and_is_judged_against_its_written_binding(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the lock the replace would be judged against the stored bindings before the save
    # wrote its custom-slot binding, and both would succeed: a programs template on a state a
    # stored binding writes with custom jq.
    stored = Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    saving = binding(custom="injection")
    replace: asyncio.Task[None] | None = None

    async def _replace() -> None:
        async with bound_view(None):
            await svc.put_template(make_template("programs"), replace=True)

    async with saved_binding(door_app(svc), saving, holder=hook_holder("status-hook")):
        replace = asyncio.get_running_loop().create_task(_replace(), context=_fresh_context())
        await asyncio.sleep(0.01)
        assert not replace.done()
        stored.bindings.append((hook_holder("status-hook"), saving))
    with pytest.raises(TemplateInUseError, match="hook 'status-hook' state binding injection jq on state 'alerts'"):
        await asyncio.wait_for(replace, WAIT_TIMEOUT_S)
    current = await svc.get_template(TEMPLATE)
    assert current is not None
    assert current.reads == "free"


async def test_a_state_delete_waits_for_a_binding_save_and_is_refused_by_its_binding(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_access_control(monkeypatch, enable=False)
    written: list[ReferenceHolder] = []

    async def lister(_states: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
        return {STATE.name: list(written)}

    svc.register_consumer_lister("conversation config", lister)
    await _declared(svc, (TEMPLATE, "free"))
    async with saved_binding(
        door_app(svc), binding(templates=[TEMPLATE]), holder=conversation_config_holder("tool", "echo")
    ):
        delete = asyncio.get_running_loop().create_task(svc.delete_declaration(STATE.name), context=_fresh_context())
        await asyncio.sleep(0.01)
        assert not delete.done()
        summary = "conversation config tool/echo binds state 'alerts'"
        written.append(holder_kinds.CONVERSATION_CONFIG.holder(name="echo", summary=summary))
    with pytest.raises(DeclarationInUseError, match=summary):
        await asyncio.wait_for(delete, WAIT_TIMEOUT_S)
    assert await svc.get_declaration(STATE.name) is not None


# -- one region, many bindings --------------------------------------------------------------------


async def test_a_binding_admitted_earlier_in_the_region_judges_a_later_one_as_if_stored(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "programs"))
    async with binding_save(door_app(svc)) as save:
        await save.admit(binding(custom="update"), holder=preset_holder("first"))
        with pytest.raises(TemplateValidationError, match="preset 'first' state binding update jq on state 'alerts'"):
            await save.admit(binding(templates=[TEMPLATE]), holder=preset_holder("second"))
    assert await _attached(svc) == []


async def test_an_undone_region_detaches_what_it_attached_and_is_closed(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin of the region's API: an undo detaches, closes the region, and the exit leaves it alone."""
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))

    async def undone_then_failed() -> None:
        async with binding_save(door_app(svc)) as save:
            await save.admit(binding(templates=[TEMPLATE]), holder=preset_holder("row"))
            await save.undo()
            assert await _attached(svc) == []
            with pytest.raises(RuntimeError, match="closed"):
                await save.undo()
            with pytest.raises(RuntimeError, match="closed"):
                await save.admit(binding(templates=[TEMPLATE]), holder=preset_holder("late"))
            raise _write_failed()

    with pytest.raises(_WriteFailedError):
        await undone_then_failed()
    assert await _attached(svc) == []


async def test_a_region_the_body_did_not_undo_keeps_on_exit(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pin of the region's API: a normal exit keeps the attachments and closes the region."""
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    async with binding_save(door_app(svc)) as save:
        await save.admit(binding(templates=[TEMPLATE]), holder=preset_holder("row"))
    assert await _attached(svc) == [TEMPLATE]
    with pytest.raises(RuntimeError, match="closed"):
        await save.admit(binding(templates=[TEMPLATE]), holder=preset_holder("late"))


# -- check_attach ---------------------------------------------------------------------------------


async def test_check_attach_refuses_where_attach_does_and_writes_nothing(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Design pin: the admission without the write.
    Stored(monkeypatch, [(hook_holder("status-hook"), binding(custom="injection"))])
    await _declared(svc, (TEMPLATE, "free"), (_OTHER, "programs"))
    with pytest.raises(RecordOutOfReachError):
        await svc.check_attach(STATE.name, "missing-view", AttachBody(path=["missing-view"]))
    with pytest.raises(TemplateValidationError):
        await svc.check_attach(STATE.name, _OTHER, AttachBody(path=[_OTHER]))
    await svc.check_attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    assert await _attached(svc) == []
    await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    with pytest.raises(AttachConflictError):
        await svc.check_attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))


# -- the doors ------------------------------------------------------------------------------------


class _FailingHooksManager(InMemoryHooksManager):
    async def _store_hook(self, params: HookParams) -> bool:
        raise _WriteFailedError("the hook store failed")


async def test_a_hook_whose_store_fails_leaves_no_attachment(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    params = HookParams(
        name="h1",
        topic="events",
        target_kind="tool",
        target_name="notify",
        owner="k-fire",
        runs_as="k-fire",
        runs_as_fingerprint="fp-fire",
        state_binding=binding(templates=[TEMPLATE]),
    )
    with pytest.raises(_WriteFailedError):
        await _FailingHooksManager(HooksSettings()).register(params)
    assert await _attached(svc) == []
    assert hook_holder("h1").label() == "hook 'h1'"


async def test_a_conversation_config_whose_store_fails_leaves_no_attachment(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tai42_contract.conversations import TargetConversationConfig

    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))

    class _Store:
        async def upsert(self, config: TargetConversationConfig) -> bool:
            raise _WriteFailedError("the config store failed")

    config = TargetConversationConfig(
        target_kind="tool", target_name="lookup", state_binding=binding(templates=[TEMPLATE])
    )
    with pytest.raises(_WriteFailedError):
        await write_target_config(config, store=_Store())  # type: ignore[arg-type]  # the store's upsert alone
    assert await _attached(svc) == []
    assert conversation_config_holder("tool", "lookup").label() == "conversation config 'tool/lookup'"


def _schedule_row(name: str, saved: StateBinding) -> dict[str, Any]:
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    kwargs = {"tool": "cleanup", SCHEDULE_STATE_BINDING_ARG: saved.model_dump()}
    return {"name": name, "kwargs": kwargs, "ownership": owned_by("alice")}


class _ImportTool:
    """The tools of a backend with no schedule: records each import's row names, and its write among the events."""

    def __init__(self, svc: StatesService) -> None:
        self._svc = svc
        self.calls: list[list[str]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> Any:
        if key == schedules_section.SCHEDULE_EXPORT_TOOL:
            return []
        fake_store(self._svc).events.append(("write",))
        self.calls.append([row["name"] for row in arguments["schedules"]])
        return {
            "created": len(arguments["schedules"]),
            "updated": 0,
            "skipped": 0,
            "skipped_existing": [],
            "errors": [],
        }


@pytest.mark.usefixtures("access_control_off")
async def test_a_schedules_restore_judges_and_writes_its_rows_in_one_region_and_attaches_nothing(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "programs"), (_OTHER, "free"))
    await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    events = fake_store(svc).events
    events.clear()
    tool = _ImportTool(svc)
    rows = [
        _schedule_row("a", binding(templates=[TEMPLATE])),
        _schedule_row("b", binding(custom="injection")),
        _schedule_row("c", binding(templates=[_OTHER])),
        _schedule_row("d", binding(custom="named")),
    ]
    with tai42_app.bound(SimpleNamespace(storage=InlineStorage(), tools=tool)):
        report = await schedules_section._import_schedules(rows)
    assert tool.calls == [["a", "d"]]
    assert events == [("enter",), ("write",), ("exit",)]
    assert await _attached(svc) == [TEMPLATE]
    assert (report.created, report.skipped) == (2, 2)
    custom_slot, unattached = report.errors
    assert custom_slot.startswith("schedule 'b' (row 1): ")
    assert f"programs template(s) ['{TEMPLATE}']" in custom_slot
    assert unattached == f"schedule 'c' (row 2): template '{_OTHER}' is not attached on state '{STATE.name}'"


# -- the preset restore checker -------------------------------------------------------------------


@pytest.mark.parametrize("import_fails", [False, True])
async def test_the_preset_restore_checker_holds_the_lock_until_the_import_ends_and_attaches_nothing(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, import_fails: bool
) -> None:
    from tai42_skeleton.presets import definition

    async def _document_rules_pass(body: Any, **_rules: Any) -> None:
        return None

    monkeypatch.setattr(definition, "_check_document", _document_rules_pass)
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    await svc.attach(STATE.name, TEMPLATE, AttachBody(path=[TEMPLATE]))
    events = fake_store(svc).events
    events.clear()
    opener = restore_check_opener("preset")
    assert opener is not None
    record = DocumentRecord(
        id=1,
        kind="preset",
        name="restored",
        active_version=1,
        created_at="2024-01-01T00:00:00+00:00",
        ownership=DEPLOYMENT_PRESET_FIELDS,
    )
    body = {
        "base_tool": "echo",
        "description": "a preset",
        "state_binding": binding(templates=[TEMPLATE]).model_dump(mode="json"),
    }

    async def _restore() -> None:
        async with opener() as check:
            await check(record, body)
            events.append(("write",))
            if import_fails:
                raise _write_failed()

    if import_fails:
        with pytest.raises(_WriteFailedError):
            await _restore()
    else:
        await _restore()
    assert events == [("enter",), ("write",), ("exit",)]
    assert await _attached(svc) == [TEMPLATE]


# -- helpers --------------------------------------------------------------------------------------


def _fresh_context() -> Any:
    """A context holding none of the caller's context variables: a task started elsewhere."""
    import contextvars

    return contextvars.Context()
