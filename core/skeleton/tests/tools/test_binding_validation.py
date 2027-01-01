"""A door binding's save validation: attach-on-use, named-reference resolution, slot compile and
the programs rule — the dry run (:func:`validate_binding`) and the save region's admission,
driven against a lightweight fake ``states`` facet (the real jq engine runs; only the store is
faked)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateInjection,
    StateTemplateDocument,
    StateUpdate,
)
from tai42_contract.states.errors import (
    AttachConflictError,
    StateNotFoundError,
    ValueValidationError,
)
from tai42_contract.template import TemplatedText
from tai42_kit.utils.data import JqCompileError

from tai42_skeleton.tools.binding_save import saved_binding, validate_binding, validate_restored_binding

from .._fakes.memory_resource_manager import resource_manager_holding
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import HeldStoredFiles, install_stored_file_ownership
from ._fake_states_facet import (
    BY_ID_PROVIDER,
    WINDOW_PARAMS,
    FakeStates,
    fake_app,
    fake_storage,
    rows_binding,
    rows_states,
    rows_template,
)


@pytest.fixture(autouse=True)
def _by_id_stored_files(monkeypatch: pytest.MonkeyPatch) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    install_stored_file_ownership(monkeypatch, HeldStoredFiles(BY_ID_PROVIDER))


async def _save(app: Any, binding: StateBinding) -> None:
    """Save ``binding`` through a binding save region whose door write completes."""
    async with saved_binding(app, binding, holder=None):
        pass


# -- attach-on-use / validate at save -----------------------------------------
async def test_attach_on_use_attaches_absent_and_skips_present_idempotently() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"v": {"purpose": "input", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    # 'planner' already attached → skipped; 'other' absent → attached once.
    tpl2 = StateTemplateDocument.model_validate({"name": "other", "schema": {"type": "object"}, "template_jq": {}})
    states._templates["other"] = tpl2
    b = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), templates=["planner", "other"])]
    )
    await _save(fake_app(states), b)
    assert states.attached_now == [("status", "other", ["other"])]


async def test_attach_failure_or_occupied_path_fails_the_save() -> None:
    # An attach admitted by the validation but raising at its write propagates loudly.
    class BoomStates(FakeStates):
        async def check_attach(self, state, template, body):
            return None

        async def attach(self, state, template, body):
            raise AttachConflictError("occupied")

    b = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), templates=["dup"])])
    with pytest.raises(AttachConflictError):
        await _save(fake_app(BoomStates(attached={"status": []})), b)


async def test_named_update_without_adapter_but_declared_params_is_refused_at_save() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"put": {"purpose": "update", "params": ["id"], "writes": [], "jq": {"content": "[]"}}},
        }
    )
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".id"), updates=[StateUpdate(template_jq="put")]
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="no adapter"):
        await _save(fake_app(states), b)


async def test_validate_binding_resolves_a_declared_template_without_attaching() -> None:
    # The dry-run (validate) seam performs NO attach: a named program in a template the
    # binding declares to attach resolves against the declared set, and nothing is attached.
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"v": {"purpose": "input", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": []}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                templates=["planner"],
                input_injections=[StateInjection(template_jq="v", into="x")],
            )
        ]
    )
    await validate_binding(fake_app(states), b, holder=None)
    assert states.attached_now == []  # dry run attaches nothing


async def test_save_resolves_every_named_program_in_one_call_with_its_purpose_and_the_bindings_templates() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {
                "v": {"purpose": "input", "jq": {"content": "."}},
                "put": {"purpose": "update", "params": ["id"], "writes": [], "jq": {"content": "[]"}},
            },
        }
    )
    states = FakeStates(attached={"status": []}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                templates=["planner"],
                input_injections=[StateInjection(template_jq="v", into="x")],
                updates=[StateUpdate(template_jq="planner.put", adapter=TemplatedText(content="{id: .}"))],
            )
        ]
    )
    await validate_binding(fake_app(states), b, holder=None)
    assert states.resolve_tjq_batches == [
        [("status", "v", "input", ["planner"]), ("status", "planner.put", "update", ["planner"])]
    ]


async def test_save_refuses_an_unqualified_name_another_attached_template_also_declares() -> None:
    # ``mark`` is unique among the binding's own templates, but ``other`` — attached on the state —
    # declares it too: the run-time resolver would refuse it, so the save refuses it.
    def _tpl(name: str) -> StateTemplateDocument:
        return StateTemplateDocument.model_validate(
            {
                "name": name,
                "schema": {"type": "object"},
                "template_jq": {"mark": {"purpose": "input", "jq": {"content": "."}}},
            }
        )

    states = FakeStates(attached={"status": ["other"]}, templates={"planner": _tpl("planner"), "other": _tpl("other")})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                templates=["planner"],
                input_injections=[StateInjection(template_jq="mark", into="x")],
            )
        ]
    )
    with pytest.raises(ValueValidationError, match=r"\(other, planner\); qualify it as <template>\.mark"):
        await validate_binding(fake_app(states), b, holder=None)


async def test_validate_binding_compiles_scope_custom_and_qualified_named_exprs() -> None:
    # One binding exercising every validate branch WITHOUT attaching: scope_expr, a custom-jq
    # injection, a custom-jq update with an op_id, and a qualified named update carrying an
    # adapter — the named one resolved against a declared (un-attached) template while an
    # unrelated attached template is skipped.
    planner = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["other"]}, templates={"planner": planner})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                scope_expr=TemplatedText(content=".ok"),
                templates=["planner"],
                input_injections=[StateInjection(jq=TemplatedText(content="{v: .}"), into="x")],
                updates=[
                    StateUpdate(jq=TemplatedText(content="[]"), op_id=TemplatedText(content=".id")),
                    StateUpdate(template_jq="planner.mark", adapter=TemplatedText(content="{v: 1}")),
                ],
            )
        ]
    )
    await validate_binding(fake_app(states), b, holder=None)
    assert states.attached_now == []


async def test_validate_binding_qualified_unknown_template_is_refused() -> None:
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                updates=[StateUpdate(template_jq="ghost.mark")],
            )
        ]
    )
    with pytest.raises(StateNotFoundError, match="not attached"):
        await validate_binding(fake_app(states), b, holder=None)


async def test_validate_binding_ambiguous_program_is_refused() -> None:
    tpl_a = StateTemplateDocument.model_validate(
        {
            "name": "a",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "jq": {"content": "."}}},
        }
    )
    tpl_b = StateTemplateDocument.model_validate(
        {
            "name": "b",
            "schema": {"type": "object"},
            "template_jq": {"mark": {"purpose": "update", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["a", "b"]}, templates={"a": tpl_a, "b": tpl_b})
    b = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".id"), updates=[StateUpdate(template_jq="mark")]
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="more than one"):
        await validate_binding(fake_app(states), b, holder=None)


async def test_validate_binding_purpose_mismatch_is_refused() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {"vin": {"purpose": "input", "jq": {"content": "."}}},
        }
    )
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status", subject_expr=TemplatedText(content=".id"), updates=[StateUpdate(template_jq="vin")]
            )
        ]
    )
    with pytest.raises(ValueValidationError, match="has purpose"):
        await validate_binding(fake_app(states), b, holder=None)


async def test_validate_binding_missing_declared_template_is_a_loud_refusal() -> None:
    # A declared template that does not exist cannot be attached — the dry run refuses it,
    # the SAME rejection the save seam's attach would raise, without attaching.
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), templates=["ghost"])]
    )
    with pytest.raises(StateNotFoundError, match="does not exist"):
        await validate_binding(fake_app(states), b, holder=None)
    assert states.attached_now == []


async def test_named_injection_referencing_unknown_program_is_refused_at_save() -> None:
    tpl = StateTemplateDocument.model_validate({"name": "planner", "schema": {"type": "object"}, "template_jq": {}})
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                input_injections=[StateInjection(template_jq="ghost", into="x")],
            )
        ]
    )
    with pytest.raises(StateNotFoundError):
        await _save(fake_app(states), b)


async def test_save_resolves_one_batch_per_attached_state_and_none_for_a_state_without_named_programs() -> None:
    tpl = StateTemplateDocument.model_validate(
        {
            "name": "planner",
            "schema": {"type": "object"},
            "template_jq": {
                "v": {"purpose": "input", "jq": {"content": "."}},
                "put": {"purpose": "update", "params": [], "writes": [], "jq": {"content": "[]"}},
            },
        }
    )
    states = FakeStates(attached={"status": ["planner"], "events": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(content=".id"),
                input_injections=[StateInjection(template_jq="v", into="x")],
                updates=[StateUpdate(template_jq="put")],
            ),
            StateAttach(
                state="relay",
                subject_expr=TemplatedText(content=".id"),
                input_injections=[StateInjection(jq=TemplatedText(content="."), into="y")],
            ),
            StateAttach(
                state="events",
                subject_expr=TemplatedText(content=".id"),
                updates=[StateUpdate(template_jq="planner.put")],
            ),
        ]
    )
    await _save(fake_app(states), b)
    assert states.resolve_tjq_batches == [
        [("status", "v", "input", []), ("status", "put", "update", [])],
        [("events", "planner.put", "update", [])],
    ]


@pytest.mark.parametrize(
    ("injections", "expected"),
    [
        # The refused named reference comes first: its refusal is the save's.
        (
            [StateInjection(template_jq="ghost", into="x"), StateInjection(jq=TemplatedText(content="(("), into="y")],
            StateNotFoundError,
        ),
        # A bad custom jq comes first: its compile error is the save's, not the later slot's refusal.
        (
            [StateInjection(jq=TemplatedText(content="(("), into="y"), StateInjection(template_jq="ghost", into="x")],
            JqCompileError,
        ),
    ],
)
async def test_save_refuses_at_the_first_failing_slot_in_slot_order(
    injections: list[StateInjection], expected: type[Exception]
) -> None:
    tpl = StateTemplateDocument.model_validate({"name": "planner", "schema": {"type": "object"}, "template_jq": {}})
    states = FakeStates(attached={"status": ["planner"]}, templates={"planner": tpl})
    b = StateBinding(
        states=[StateAttach(state="status", subject_expr=TemplatedText(content=".id"), input_injections=injections)]
    )
    with pytest.raises(expected) as excinfo:
        await _save(fake_app(states), b)
    assert type(excinfo.value) is expected
    assert len(states.resolve_tjq_batches) == 1


# -- by-id slots: render-then-compile at save --------------------------------
@pytest.mark.parametrize("check", [_save, lambda app, b: validate_binding(app, b, holder=None)])
async def test_a_slot_naming_an_id_the_store_lacks_is_refused_before_any_render(check: Any) -> None:
    # The stored-id check runs first and reads every slot, so a missing id is refused with
    # its site even where the render would answer something else.
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(id="jq/subject"),
                updates=[StateUpdate(jq=TemplatedText(content="[]"), op_id=TemplatedText(id="jq/op"))],
            )
        ]
    )
    with pytest.raises(ValueValidationError) as caught:
        await check(fake_app(states, resources={"jq/subject": ".id", "jq/op": ".id"}), b)
    assert str(caught.value) == (
        "stored id 'jq/subject' at states[0].subject_expr is not a stored template\n"
        "stored id 'jq/op' at states[0].updates[0].op_id is not a stored template"
    )
    assert states.attached_now == []


async def test_by_id_slots_resolve_and_compile_at_save() -> None:
    # By-id slots across every jq position resolve to their programs, which then compile with
    # the binding's prelude; the save accepts them and attaches nothing beyond the declared use.
    states = FakeStates(attached={"status": []}, templates={})
    resources = {
        "subj": ".id",
        "scope": ".ok",
        "inj": "{v: .}",
        "upd": "[]",
        "op": ".id",
    }
    b = StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(id="subj"),
                scope_expr=TemplatedText(id="scope"),
                input_injections=[StateInjection(jq=TemplatedText(id="inj"), into="x")],
                updates=[StateUpdate(jq=TemplatedText(id="upd"), op_id=TemplatedText(id="op"))],
            )
        ]
    )
    await _save(fake_app(states, resources=resources), b)
    assert states.attached_now == []


async def test_by_id_slot_whose_stored_body_cannot_be_rendered_fails_the_save_loudly() -> None:
    # A stored slot body with broken Jinja fails its render at save: a LOUD refusal naming the
    # slot and the id, never an unmapped template-engine error.
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(id="broken-expr"))])
    app: Any = SimpleNamespace(
        states=states, storage=fake_storage(resource_manager_holding({"broken-expr": "{{ oops"}))
    )
    with pytest.raises(
        ValueValidationError,
        match=r"state binding subject_expr for state 'status' references stored id 'broken-expr', "
        r"which could not be rendered",
    ):
        await _save(app, b)


async def test_inline_slot_that_cannot_be_rendered_fails_the_save_loudly() -> None:
    states = FakeStates(attached={"status": []}, templates={})
    b = StateBinding(states=[StateAttach(state="status", subject_expr=TemplatedText(content='"{{ oops"'))])
    app: Any = SimpleNamespace(states=states, storage=fake_storage(resource_manager_holding({})))
    with pytest.raises(
        ValueValidationError,
        match=r"state binding subject_expr for state 'status' is not a renderable template",
    ):
        await _save(app, b)


async def test_save_refuses_a_params_program_named_without_a_params_jq() -> None:
    b = rows_binding(injections=[StateInjection(template_jq="window", into="w")])
    with pytest.raises(ValueValidationError, match=r"'window'.*declares params \['alpha', 'beta'\].*no params jq"):
        await _save(fake_app(rows_states()), b)


async def test_save_refuses_a_params_jq_on_a_program_declaring_none() -> None:
    b = rows_binding(injections=[StateInjection(template_jq="total", params=WINDOW_PARAMS, into="count")])
    with pytest.raises(ValueValidationError, match=r"'total'.*declares no params but the binding carries a params jq"):
        await _save(fake_app(rows_states()), b)


async def test_save_compiles_a_params_jq_with_no_variables_of_its_own() -> None:
    b = rows_binding(
        injections=[StateInjection(template_jq="window", params=TemplatedText(content="$input"), into="w")]
    )
    with pytest.raises(JqCompileError):
        await _save(fake_app(rows_states()), b)
    await _save(
        fake_app(rows_states()),
        rows_binding(injections=[StateInjection(template_jq="window", params=WINDOW_PARAMS, into="w")]),
    )


@pytest.mark.parametrize(
    ("injections", "updates", "slot"),
    [
        ([StateInjection(jq=TemplatedText(content=".rows"), into="rows")], [], "injection jq"),
        ([], [StateUpdate(jq=TemplatedText(content="[]"))], "update jq"),
    ],
)
async def test_save_refuses_a_custom_slot_on_a_state_holding_a_programs_template(
    injections: list[StateInjection], updates: list[StateUpdate], slot: str
) -> None:
    b = rows_binding(injections=injections, updates=updates)
    named = "injection" if slot == "injection jq" else "update"
    with pytest.raises(
        ValueValidationError,
        match=rf"{slot} on state 'status' is refused: .*\['rows-view'\], read and changed only through its "
        rf"template's programs; use a template_jq {named}",
    ):
        await _save(fake_app(rows_states(reads="programs")), b)


async def test_dry_run_refuses_a_custom_slot_when_a_declared_template_it_would_attach_is_programs() -> None:
    states = rows_states(reads="programs", attached=False)
    b = rows_binding(injections=[StateInjection(jq=TemplatedText(content="."), into="d")], templates=["rows-view"])
    with pytest.raises(ValueValidationError, match="read and changed only through its template's programs"):
        await validate_binding(fake_app(states), b, holder=None)
    assert states.attached_now == []


async def test_save_accepts_custom_slots_on_a_free_state() -> None:
    states = rows_states(reads="free")
    b = rows_binding(
        injections=[StateInjection(jq=TemplatedText(content="."), into="d")],
        updates=[StateUpdate(jq=TemplatedText(content="[]"))],
    )
    await _save(fake_app(states), b)


async def test_save_with_named_slots_only_reads_no_attachment_renderings() -> None:
    states = rows_states(reads="programs")
    b = rows_binding(
        injections=[StateInjection(template_jq="window", params=WINDOW_PARAMS, into="w")],
        updates=[StateUpdate(template_jq="put")],
    )
    await _save(fake_app(states), b)
    assert states.rendered_attachment_reads == []


# -- a restore asks the records only -----------------------------------------------------------


class _NoRender:
    async def render_templated_text(self, text: TemplatedText, locales: tuple[str, ...] = ()) -> str:
        raise AssertionError(f"rendered {text!r}")


def _private_slot_binding(subject: str = "x/subj") -> StateBinding:
    return StateBinding(
        states=[
            StateAttach(
                state="status",
                subject_expr=TemplatedText(id=subject),
                updates=[StateUpdate(jq=TemplatedText(content='{% include "x/upd" %}'))],
            )
        ]
    )


async def test_a_restored_binding_naming_another_maker_s_private_files_renders_none_and_attaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.stored_file_ownership import stage_another_makers_private_file

    records = stage_another_makers_private_file(monkeypatch, "x/subj")
    records.own("x/upd", "x")
    states = FakeStates(attached={"status": []}, templates={})
    app: Any = SimpleNamespace(states=states, storage=SimpleNamespace(resource_manager=_NoRender(), provider=None))

    with bound_caller_identity("root", is_admin=True):
        with pytest.raises(ValueValidationError, match=r"stored id 'x/subj' at states\[0\]\.subject_expr is not"):
            await _save(app, _private_slot_binding())
        await validate_restored_binding(app, _private_slot_binding(), holder=None)

    absent = _private_slot_binding("x/absent")
    with bound_caller_identity("root", is_admin=True), pytest.raises(ValueValidationError, match="'x/absent'"):
        await validate_restored_binding(app, absent, holder=None)


async def test_a_restore_refuses_a_template_not_attached_and_attaches_none() -> None:
    states = FakeStates(attached={"status": []}, templates={"rows-view": rows_template()})
    with pytest.raises(StateNotFoundError, match=r"^template 'rows-view' is not attached on state 'status'$"):
        await validate_restored_binding(fake_app(states), rows_binding(templates=["rows-view"]), holder=None)
    assert states.attached_now == []


@pytest.mark.parametrize(
    "sharing", [{}, {"visibility": "shared", "shared_with": ["root"]}], ids=["private", "shared-with-the-restorer"]
)
async def test_a_restored_binding_whose_inline_slot_computes_its_include_name_renders_nothing(
    monkeypatch: pytest.MonkeyPatch, sharing: dict[str, Any]
) -> None:
    from tai42_contract.app import tai42_app

    from tai42_skeleton.app import instance
    from tai42_skeleton.app.build import build_app

    from .._fakes.caller_identity import bound_caller_identity
    from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
    from .._fakes.memory_storage import InMemoryBytesStorage

    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, "x/part", ".key", owner="x", **sharing)
        app: Any = SimpleNamespace(
            states=FakeStates(attached={"status": []}, templates={}), storage=instance.app.storage
        )
        binding = StateBinding(
            states=[StateAttach(state="status", subject_expr=TemplatedText(content='{% include "x/pa" ~ "rt" %}'))]
        )
        provider = instance.app.storage.provider
        assert isinstance(provider, InMemoryBytesStorage)

        with bound_caller_identity("root", is_admin=True):
            await validate_restored_binding(app, binding, holder=None)

        assert [call for call in provider.calls if call[0] != "stat"] == []
