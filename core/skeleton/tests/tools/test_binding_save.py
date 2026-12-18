"""The binding save region: one fleet-wide lock, one validation, attachments kept only if the save completes.

Driven against the in-memory ``FakeStatesStore`` (no live database) through the states service
and its facet, with the platform attach validator registered. A door's region admits its
binding — validated, its absent declared templates attached — then the door writes its definition
inside it; a body that raises detaches what the region attached. Tests named as design pins (the
success path keeping its attachments, the role kind's restore opener, ``check_attach``) pin the
design rather than a failure the region fixes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.hooks.models import HookParams
from tai42_contract.states import StateBinding
from tai42_contract.states.errors import (
    AttachConflictError,
    DeclarationInUseError,
    SchemaNarrowsError,
    StateNotFoundError,
    StatePendingSaveTimeoutError,
    StatesError,
    TemplateInUseError,
    TemplateValidationError,
    ValueValidationError,
)
from tai42_contract.states.models import AttachBody, WriteOrigin

from tai42_skeleton.app import instance
from tai42_skeleton.backup import sections
from tai42_skeleton.conversations.target_config import write_target_config
from tai42_skeleton.hooks.managers.in_memory_hooks_manager import InMemoryHooksManager
from tai42_skeleton.hooks.settings import HooksSettings
from tai42_skeleton.states.service import StatesService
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
    schedule_holder,
)
from tai42_skeleton.versioning.restore_checks import restore_check_opener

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
)
from ._binding_save_fixtures import template as make_template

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
    assert caught.value.__cause__ is full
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
    assert caught.value.__cause__ is full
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
    await asyncio.wait_for(outside, timeout=1)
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
        await svc.put_template(make_template("programs"), replace=True)

    async with saved_binding(door_app(svc), saving, holder=hook_holder("status-hook")):
        replace = asyncio.get_running_loop().create_task(_replace(), context=_fresh_context())
        await asyncio.sleep(0.01)
        assert not replace.done()
        stored.bindings.append((hook_holder("status-hook"), saving))
    with pytest.raises(TemplateInUseError, match="hook 'status-hook' state binding injection jq on state 'alerts'"):
        await asyncio.wait_for(replace, timeout=1)
    current = await svc.get_template(TEMPLATE)
    assert current is not None
    assert current.reads == "free"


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
    with pytest.raises(StateNotFoundError):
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
        tool="notify",
        execution_key="k-fire",
        execution_key_fingerprint="fp-fire",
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


def _schedule_row(name: str, template: str | None = None, *, custom: str | None = None) -> dict[str, Any]:
    from tai42_kit.utils.schedule_subject import SCHEDULE_STATE_BINDING_ARG

    saved = binding(templates=[template] if template is not None else None, custom=custom)
    return {"name": name, "kwargs": {"tool": "cleanup", SCHEDULE_STATE_BINDING_ARG: saved.model_dump()}}


def _row_report(*, created: int = 0, skipped_existing: bool = False, error: str | None = None) -> dict[str, Any]:
    """The backend's report over one row: written, left as stored, or refused with ``error`` (named by the tool)."""
    return {
        "created": created,
        "updated": 0,
        "skipped": int(skipped_existing or error is not None),
        "skipped_existing": [0] if skipped_existing else [],
        "errors": [] if error is None else [{"index": 0, "error": error}],
    }


class _ImportTool:
    """The schedule import tool: answers each call from its rows' names, recording each call's row names."""

    def __init__(self, answers: dict[str, dict[str, Any] | Exception]) -> None:
        self._answers = answers
        self.calls: list[list[str]] = []

    async def run_tool(self, key: str, arguments: dict[str, Any]) -> Any:
        names = [row["name"] for row in arguments["schedules"]]
        self.calls.append(names)
        answer = self._answers[names[0]]
        if isinstance(answer, Exception):
            raise answer
        return {**answer, "errors": [{**entry, "name": names[0]} for entry in answer["errors"]]}


async def _restore_schedules(rows: list[dict[str, Any]], tool: _ImportTool) -> Any:
    with tai42_app.bound(SimpleNamespace(storage=InlineStorage(), tools=tool)):
        return await sections._import_schedules(rows)


_S2_REFUSED = (
    "schedule 'S2' (row 1): schedule 'S1' state binding injection jq on state 'alerts' is refused: the state "
    f"holds the programs template(s) ['{TEMPLATE}'], read and changed only through its template's programs; "
    "use a template_jq injection"
)


@pytest.mark.parametrize("verdict", ["skipped_existing", "error"])
async def test_a_row_the_backend_does_not_write_does_not_admit_its_holders_stored_binding(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    Stored(monkeypatch, [(schedule_holder("S1"), binding(custom="injection"))])
    await _declared(svc, (TEMPLATE, "programs"))
    s1 = _row_report(skipped_existing=True) if verdict == "skipped_existing" else _row_report(error="bad cadence")
    tool = _ImportTool({"S1": s1, "S2": _row_report(created=1)})
    report = await _restore_schedules([_schedule_row("S1", TEMPLATE), _schedule_row("S2", TEMPLATE)], tool)
    assert await _attached(svc) == []
    own = ["schedule 'S1' (row 0): bad cadence"] if verdict == "error" else []
    assert report.errors == [*own, _S2_REFUSED]
    assert report.created == 0
    assert tool.calls == [["S1"]]


async def test_a_row_refused_only_by_a_row_the_backend_does_not_write_is_restored(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [(schedule_holder("S1"), binding(custom="injection"))])
    await _declared(svc, (TEMPLATE, "programs"))
    tool = _ImportTool({"S1": _row_report(skipped_existing=True), "S2": _row_report(created=1)})
    report = await _restore_schedules([_schedule_row("S1", TEMPLATE), _schedule_row("S2", custom="injection")], tool)
    assert await _attached(svc) == []
    assert report.errors == []
    assert report.created == 1
    assert report.details["skipped_existing"] == 1
    assert tool.calls == [["S1"], ["S2"]]


@pytest.mark.parametrize("verdict", ["skipped_existing", "error"])
async def test_a_row_the_backend_does_not_write_leaves_a_state_with_records_as_it_was(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    await svc.replace(STATE.name, _subject(), _RECORD, origin=WriteOrigin())
    schema = await svc.effective_schema_for(STATE.name)
    row = _row_report(skipped_existing=True) if verdict == "skipped_existing" else _row_report(error="bad cadence")
    report = await _restore_schedules([_schedule_row("a", TEMPLATE)], _ImportTool({"a": row}))
    assert report.errors == (["schedule 'a' (row 0): bad cadence"] if verdict == "error" else [])
    assert await _attached(svc) == []
    assert await svc.effective_schema_for(STATE.name) == schema
    assert await _record(svc) == _RECORD
    assert await svc.list_migrations(STATE.name) == []


async def test_a_schedules_restore_keeps_only_the_written_rows_attachments(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    third = "third-view"
    await _declared(svc, (TEMPLATE, "free"), (_OTHER, "free"), (third, "free"))
    tool = _ImportTool(
        {
            "a": _row_report(created=1),
            "b": _row_report(error="unsupported schedule"),
            "c": _row_report(skipped_existing=True),
        }
    )
    rows = [_schedule_row("a", TEMPLATE), _schedule_row("b", _OTHER), _schedule_row("c", third)]
    report = await _restore_schedules(rows, tool)
    assert await _attached(svc) == [TEMPLATE]
    assert tool.calls == [["a"], ["b"], ["c"]]
    assert report.created == 1
    assert report.details["skipped_existing"] == 1
    assert report.errors == ["schedule 'b' (row 1): unsupported schedule"]


async def test_a_schedules_restore_whose_import_raises_keeps_the_rows_written_before_it(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch
) -> None:
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"), (_OTHER, "free"))
    tool = _ImportTool({"a": _row_report(created=1), "b": ConnectionError("backend down")})
    with pytest.raises(ConnectionError):
        await _restore_schedules([_schedule_row("a", TEMPLATE), _schedule_row("b", _OTHER)], tool)
    assert await _attached(svc) == [TEMPLATE]
    assert tool.calls == [["a"], ["b"]]
    assert schedule_holder("a").label() == "schedule 'a'"


# -- the versioned restore checkers ---------------------------------------------------------------


def _preset_doc(template: str) -> dict[str, Any]:
    raw = binding(templates=[template]).model_dump(mode="json")
    return {"base_tool": "echo", "description": "a preset", "state_binding": raw}


@pytest.mark.parametrize("import_fails", [False, True])
async def test_the_preset_restore_checker_keeps_its_attachments_only_if_the_import_commits(
    svc: StatesService, monkeypatch: pytest.MonkeyPatch, import_fails: bool
) -> None:
    from tai42_skeleton.presets import definition

    async def _document_rules_pass(body: Any, *, name: str) -> None:
        return None

    monkeypatch.setattr(definition, "_check_document", _document_rules_pass)
    Stored(monkeypatch, [])
    await _declared(svc, (TEMPLATE, "free"))
    opener = restore_check_opener("preset")
    assert opener is not None

    async def _restore() -> None:
        async with opener() as check:
            await check("restored", _preset_doc(TEMPLATE))
            if import_fails:
                raise _write_failed()

    if import_fails:
        with pytest.raises(_WriteFailedError):
            await _restore()
    else:
        await _restore()
    assert await _attached(svc) == ([] if import_fails else [TEMPLATE])


async def test_the_role_restore_checker_opens_on_its_check() -> None:
    # Design pin: the role kind's checker has nothing to settle; its opener yields the check.
    from tai42_skeleton.access_control import roles

    opener = restore_check_opener("role")
    assert opener is not None
    async with opener() as check:
        assert check is roles._role_restore_check


# -- helpers --------------------------------------------------------------------------------------


def _fresh_context() -> Any:
    """A context holding none of the caller's context variables: a task started elsewhere."""
    import contextvars

    return contextvars.Context()
