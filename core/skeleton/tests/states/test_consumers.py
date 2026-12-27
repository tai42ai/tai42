"""The platform's own state-consumer listers (hooks / schedules / presets).

Each family's matcher is pinned as a pure function (registry data in, rows out): a match,
a non-match, and — for schedules — the no-backend ``unavailable`` row. The lister wiring
(existence gate + the export-surface read) is pinned through the module seams so no live
process app is needed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.backend import IntervalCadence, ScheduleOwnership, ScheduleRecord
from tai42_contract.backend.scheduling import SCHEDULE_KIND
from tai42_contract.hooks import HookParams, HookSubject
from tai42_contract.hooks.models import HOOK_KIND
from tai42_contract.presets import PRESET_KIND, PresetBody
from tai42_contract.states.errors import DeclarationInUseError
from tai42_contract.states.models import StateSubject
from tai42_contract.template import TemplatedText

from tai42_skeleton.operations import NotSupportedError
from tai42_skeleton.states import consumers as consumers_mod
from tai42_skeleton.states.consumers import (
    hook_consumer_rows,
    preset_consumer_rows,
    schedule_consumer_rows,
    schedules_lister,
)
from tai42_skeleton.states.service import StatesService

from .._fakes.access_control_gate import set_access_control
from .._fakes.owned_records import FixtureRecord, record_registry
from .fake_service_store import _STATE


def _hook(name: str, *, subject_kind: str | None) -> HookParams:
    subject = (
        None
        if subject_kind is None
        else HookSubject(target_kind="agent", target_name="a", kind=subject_kind, key_expr=TemplatedText(content=".id"))
    )
    return HookParams(
        owner="k-1",
        name=name,
        topic="alerts",
        target_kind="tool",
        target_name="notify",
        runs_as="k-1",
        runs_as_fingerprint="fp-1",
        subject=subject,
    )


def test_hook_rows_match_only_a_declared_subject_kind() -> None:
    hooks = [
        _hook("on-person", subject_kind="person"),
        _hook("on-thread", subject_kind="thread"),
        _hook("no-subject", subject_kind=None),
    ]
    rows = hook_consumer_rows(hooks, {"person"})
    assert [(r.kind, r.name, r.detail) for r in rows] == [("hook", "on-person", "supplies kind person")]
    assert rows[0].owned_kind == HOOK_KIND.key
    link = rows[0].link
    assert link is not None
    assert link.token == "hooks"


def test_hook_rows_are_empty_when_no_kind_matches() -> None:
    assert hook_consumer_rows([_hook("on-thread", subject_kind="thread")], {"person"}) == []


def _schedule_record(name: str, subject: StateSubject | None) -> ScheduleRecord:
    from tai42_kit.utils.schedule_subject import SCHEDULE_SUBJECT_ARG

    kwargs: dict = {"to": "x"}
    if subject is not None:
        kwargs[SCHEDULE_SUBJECT_ARG] = subject.model_dump()
    return ScheduleRecord(
        name=name,
        target_kind="tool",
        target_name="send",
        kwargs=kwargs,
        cadence=IntervalCadence(every=60),
        paused=False,
        ownership=ScheduleOwnership(owner="deployment", visibility="private", enabled=True, shared_with=None),
    )


def test_schedule_rows_match_a_declared_subject_kind() -> None:
    subject = StateSubject(target_kind="agent", target_name="a", kind="person", key="p-1")
    records = [
        _schedule_record("nightly", subject),
        _schedule_record("no-subject", None),
    ]
    rows = schedule_consumer_rows(records, {"person"})
    assert [(r.kind, r.name, r.detail) for r in rows] == [("schedule", "nightly", "carries subject kind person")]
    assert rows[0].owned_kind == SCHEDULE_KIND.key
    link = rows[0].link
    assert link is not None
    assert link.token == "scheduling"


def test_schedule_rows_skip_an_undeclared_subject_kind() -> None:
    subject = StateSubject(target_kind="agent", target_name="a", kind="thread", key="t-1")
    assert schedule_consumer_rows([_schedule_record("nightly", subject)], {"person"}) == []


def test_schedules_lister_returns_a_muted_row_with_no_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _kinds(_state: str) -> set[str]:
        return {"person"}

    async def _raise() -> object:
        raise NotSupportedError("no installed backend exposes scheduling tools")

    monkeypatch.setattr(consumers_mod, "_declared_subject_kinds", _kinds)
    monkeypatch.setattr("tai42_skeleton.operations.schedules.export_schedules_raw", _raise)
    rows = list(_run(schedules_lister("alerts")))
    assert len(rows) == 1
    assert rows[0].kind == "schedule"
    assert rows[0].unavailable == "no scheduling backend"
    assert rows[0].name is None


def _saved_call(**fixed_kwargs: object) -> PresetBody:
    return PresetBody(base_tool="model_call", description="d", fixed_kwargs=fixed_kwargs)


def test_preset_rows_match_a_saved_model_call_that_names_a_state_builtin() -> None:
    inline = {"name": "note", "description": "d", "base_tool": "state_append"}
    bodies = {
        "assistant": _saved_call(tools=["state_merge", "echo", "state_read"], presets=[inline]),
        "reader": _saved_call(tools=["echo", "search"]),
    }
    rows = preset_consumer_rows(bodies)
    assert {r.owned_kind for r in rows} == {PRESET_KIND.key}
    # Only the state builtins land in the detail, sorted; the non-state preset drops out.
    assert [(r.kind, r.name, r.detail) for r in rows] == [
        ("preset", "assistant", "binds state_append, state_merge, state_read")
    ]
    link = rows[0].link
    assert link is not None
    assert link.token == "presets"


def test_preset_rows_skip_a_saved_model_call_that_names_no_tool() -> None:
    bodies = {
        "no-tools": _saved_call(),
        "a-pattern": _saved_call(tools=["state_*"]),
        "all": _saved_call(tools="all-readable"),
    }
    assert preset_consumer_rows(bodies) == []


def _run(coro):
    import asyncio

    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# The registered listers (process registries in, rows out)                      #
# --------------------------------------------------------------------------- #
def _fake_app(monkeypatch: pytest.MonkeyPatch, *, kinds: set[str] | None, **facets):
    """Wire ``instance.app`` with a states facet whose ``get_declaration`` reports
    ``kinds`` (``None`` ⇒ the state is undeclared), plus any extra facet stubs."""

    async def _get_declaration(_state):
        return None if kinds is None else SimpleNamespace(subject_kinds=kinds)

    app = SimpleNamespace(states=SimpleNamespace(get_declaration=_get_declaration), **facets)
    monkeypatch.setattr(consumers_mod.instance, "_app", app)
    return app


def test_declared_subject_kinds_none_for_undeclared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds=None)
    assert _run(consumers_mod._declared_subject_kinds("alerts")) is None


def test_declared_subject_kinds_for_a_declared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds={"thread"})
    assert _run(consumers_mod._declared_subject_kinds("alerts")) == {"thread"}


def test_hooks_lister_matches_declared_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds={"person"})

    async def _list_hooks():
        return {
            "on-person": _hook("on-person", subject_kind="person"),
            "on-thread": _hook("on-thread", subject_kind="thread"),
        }

    monkeypatch.setattr("tai42_skeleton.hooks.cache.get_hooks_manager", lambda: SimpleNamespace(list_hooks=_list_hooks))
    rows = _run(consumers_mod.hooks_lister("alerts"))
    assert [r.name for r in rows] == ["on-person"]


def test_hooks_lister_empty_for_undeclared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds=None)
    assert _run(consumers_mod.hooks_lister("alerts")) == []


def test_schedules_lister_reads_the_export_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds={"person"})
    subject = StateSubject(target_kind="agent", target_name="a", kind="person", key="p-1")

    async def _export():
        return [_schedule_record("nightly", subject)]

    monkeypatch.setattr("tai42_skeleton.operations.schedules.export_schedules_raw", _export)
    rows = _run(consumers_mod.schedules_lister("alerts"))
    assert [r.name for r in rows] == ["nightly"]


def test_schedules_lister_empty_for_undeclared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds=None)
    assert _run(consumers_mod.schedules_lister("alerts")) == []


def _stored_presets_app(monkeypatch: pytest.MonkeyPatch, bodies: dict[str, PresetBody]) -> SimpleNamespace:
    """A fake app storing ``bodies`` as the active and registered presets."""

    async def _bodies():
        return bodies

    return _fake_app(
        monkeypatch,
        kinds={"thread"},
        presets=SimpleNamespace(list_active_bodies=_bodies),
        preset_manager=SimpleNamespace(is_registered=bodies.__contains__, get_spec=bodies.__getitem__),
    )


def test_presets_lister_reads_the_saved_model_calls_among_the_active_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = {
        "assistant": _saved_call(tools=["state_merge"]),
        "bundle": PresetBody(base_tool="bundler", description="d", fixed_kwargs={"tools": ["state_merge"]}),
        "baked": PresetBody(base_tool="assistant", description="d", fixed_kwargs={"tools": ["state_read"]}),
    }
    _stored_presets_app(monkeypatch, bodies)
    rows = _run(consumers_mod.presets_lister("alerts"))
    assert [(r.name, r.detail) for r in rows] == [("assistant", "binds state_merge"), ("baked", "binds state_read")]


def test_presets_lister_reads_no_body_over_a_preset_with_an_authored_input(monkeypatch: pytest.MonkeyPatch) -> None:
    authored = PresetBody(
        base_tool="model_call",
        description="d",
        input_schema={"type": "object", "properties": {"tools": {"type": "string"}}},
        input_map="{prompt: .tools}",
    )
    bodies = {
        "routed": authored,
        "bad-shape": PresetBody(base_tool="routed", description="d", fixed_kwargs={"tools": "abc"}),
        "other-meaning": PresetBody(base_tool="routed", description="d", fixed_kwargs={"tools": ["state_merge"]}),
    }
    _stored_presets_app(monkeypatch, bodies)
    assert _run(consumers_mod.presets_lister("alerts")) == []


def test_presets_lister_reads_no_body_over_an_extension_branch_of_the_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies = {
        "branched": PresetBody(base_tool="model_call_exta", description="d", fixed_kwargs={"tools": ["state_merge"]})
    }
    _stored_presets_app(monkeypatch, bodies)
    assert _run(consumers_mod.presets_lister("alerts")) == []


def test_a_state_delete_is_refused_while_a_saved_model_call_names_a_state_builtin(
    monkeypatch: pytest.MonkeyPatch, unbound_svc: StatesService
) -> None:
    bodies = {"assistant": _saved_call(tools=["state_merge"]), "matcher": _saved_call(tools=["state_*"])}
    app = _stored_presets_app(monkeypatch, bodies)
    app.states = unbound_svc
    records = record_registry({"presets": {"assistant": FixtureRecord(owner="alice")}})
    app.ownership = SimpleNamespace(registration=records.get)
    set_access_control(monkeypatch, enable=False)
    _run(unbound_svc.put_declaration(_STATE))
    unbound_svc.register_consumer_lister("preset", consumers_mod.presets_lister)
    with pytest.raises(DeclarationInUseError, match="preset:assistant") as caught:
        _run(unbound_svc.delete_declaration("alerts"))
    assert "matcher" not in str(caught.value)
    del bodies["assistant"]
    # A pattern names no one tool, so the saved model call holding only a pattern holds nothing.
    _run(unbound_svc.delete_declaration("alerts"))
    assert _run(unbound_svc.get_declaration("alerts")) is None


def test_presets_lister_empty_when_no_preset_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_bodies():
        return {}

    _fake_app(monkeypatch, kinds={"thread"}, presets=SimpleNamespace(list_active_bodies=_no_bodies))
    assert _run(consumers_mod.presets_lister("alerts")) == []


def test_presets_lister_empty_for_undeclared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_app(monkeypatch, kinds=None)
    assert _run(consumers_mod.presets_lister("alerts")) == []


def test_register_platform_consumer_listers_arms_all_three(monkeypatch: pytest.MonkeyPatch) -> None:
    registered: dict[str, object] = {}
    app = SimpleNamespace(
        states=SimpleNamespace(register_consumer_lister=lambda kind, lister: registered.__setitem__(kind, lister))
    )
    monkeypatch.setattr(consumers_mod.instance, "_app", app)
    consumers_mod.register_platform_consumer_listers()
    assert set(registered) == {"hook", "schedule", "preset"}
    assert registered["hook"] is consumers_mod.hooks_lister
    assert registered["preset"] is consumers_mod.presets_lister
